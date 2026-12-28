"""Internal composition of the native MCP transition and concrete host adapters.

Only an authenticated MCP-capable release already committed with base unit
ownership is eligible. The public operator dispatcher remains closed. No
installation, schema provisioning, grant writes or release switching here.
"""
from copy import deepcopy
from pathlib import Path

import install_mcp_resources as resources
import install_mcp_transition as transition
import install_service as services
import install_transaction as tx
import install_upgrade as upgrade


class ProfileHost:
    """Concrete file/systemd adapter with read-only authenticated context.

    context() re-admits the installed candidate and original/effective
    resources. It returns history, admission, and exact existing ownership
    options. health(profile) checks the existing HTTPS authority. Tests use
    private filesystem and a simulated systemd manager, never live units.
    """
    def __init__(self, release, directory, root, *, dedicated, context, health, run=services.command,
                 observation_only=False):
        self.release, self.directory, self.root = map(Path, (release, directory, root))
        self.context, self.health = context, health
        self.adapters = {profile: services.NativeServices(self.release, dedicated=dedicated,
            with_mcp=profile == "mcp", run=run) for profile in transition.PROFILES}
        self.dedicated = dedicated
        self.observation_only = observation_only

    def _require_effects(self):
        if self.observation_only:
            raise tx.RecoveryRequired("pending release permits profile observation only")

    def _context(self):
        result = deepcopy(self.context())
        if set(result) not in ({"history", "admission", "options"},
                {"history", "admission", "options", "ownership_admission", "release_bridge_sha256"}):
            raise tx.RecoveryRequired("incomplete authenticated profile host context")
        options = result["options"]
        if (options.get("dedicated") is not self.dedicated
                or result["history"]["version"] != self.release.name
                or tx.current_target(self.root) != "releases/" + self.release.name):
            raise tx.RecoveryRequired("profile host context differs")
        resources.binding(result["admission"])
        if "ownership_admission" in result:
            from install_mcp_release import STABLE
            owner = result["ownership_admission"]
            resources.binding(owner)
            if (any(owner[k] != result["admission"][k] for k in STABLE)
                    or not tx.DIGEST.fullmatch(result["release_bridge_sha256"])):
                raise tx.RecoveryRequired("profile ownership admission differs")
        return result

    @staticmethod
    def _ownership(context):
        return context.get("ownership_admission", context["admission"])

    def stage_configuration(self, operator_config, *, confirm, expected_admission_sha256):
        """Explicitly stage config for an already committed MCP-capable base.

        This is separate from activation, uses only the existing service
        group, and cannot provision schema or create a client/grant.
        """
        self._require_effects()
        if confirm != "MCP_PROFILE_STAGE_CONFIGURATION":
            raise ValueError("explicit MCP configuration staging required")
        with tx.exclusive(self.root):
            context = self._context()
            if "release_bridge_sha256" in context:
                raise tx.RecoveryRequired("cross-release configuration must retain original ownership")
            evidence, options = context["admission"], context["options"]
            if resources.binding(evidence) != expected_admission_sha256:
                raise tx.RecoveryRequired("MCP staging admission differs")
            if any(path.exists() or path.is_symlink() for path in
                   (self.root / transition.RECEIPT, self.root / resources.DROPIN_RECEIPT)):
                raise tx.RecoveryRequired("existing profile operation requires reconciliation")
            parent = Path(options["systemd"]) / (services.API + ".d")
            expected = {services.DEDICATED_DROPIN} if self.dedicated else set()
            if parent.exists() or parent.is_symlink():
                tx.protected_dir(parent)
                if not self.dedicated or {p.name for p in parent.iterdir()} != expected:
                    raise tx.RecoveryRequired("foreign API drop-in directory")
            elif expected:
                raise tx.RecoveryRequired("dedicated API drop-in missing")
            services.verify_published_files(self.release, self.root, dedicated=self.dedicated,
                replacements=options.get("replacements", ()), historical_digests=options.get("historical_digests"),
                systemd=options["systemd"], tmpfiles=options["tmpfiles"])
            base = self.adapters["base"]
            baseline = base.profile_runtime_snapshot(api_active=True)
            if self.health("base") is not True or self._context() != context:
                raise tx.RecoveryRequired("base profile staging state changed")
            receipt = resources.publish(self.directory, self.root, operator_config, evidence,
                directory_identity=options["directory_identity"], service_gid=options["service_gid"])
            if self._context() != context or self.health("base") is not True:
                raise tx.RecoveryRequired("MCP configuration staging postcondition differs")
            base.verify_profile_runtime_continuity(baseline, api_active=True)
            self._project(context, "base")
            return receipt

    def _project(self, context, profile):
        return resources.dropin_projection(self.release, self.directory, self.root,
            self._ownership(context), enabled=profile == "mcp", **context["options"])

    def _resource_profile(self, context):
        receipt = self.root / resources.DROPIN_RECEIPT
        enabled = False
        if receipt.exists() or receipt.is_symlink():
            status = tx.read_json(receipt).get("status")
            if status not in ("ENABLED", "DISABLED"):
                raise tx.RecoveryRequired("profile drop-in requires owned reconciliation")
            enabled = status == "ENABLED"
        profile = "mcp" if enabled else "base"
        return profile, self._project(context, profile)

    def plan(self, *, source, target):
        with tx.exclusive(self.root):
            return self._plan_locked(source=source, target=target)

    def _plan_locked(self, *, source, target):
        context = self._context()
        observed, projection = self._resource_profile(context)
        if observed != source or target not in transition.PROFILES or source == target:
            raise tx.RecoveryRequired("profile source or target differs")
        # Derive target from the independently verified base ownership and
        # exact sealed drop-in, not a caller-selected path or arbitrary hash.
        candidate = {**projection, "profile": target, "dropin_sha256": None}
        if target == "mcp":
            key = ("unit", services.API + ".d/" + services.MCP_DROPIN)
            candidate["dropin_sha256"] = services.expected_file_digests(
                self.release, dedicated=self.dedicated, with_mcp=True)[key]
        plan = dict(source=source, target=target, history=context["history"],
                    admission=context["admission"], admission_sha256=resources.binding(context["admission"]),
                    source_resources_sha256=upgrade.digest(projection),
                    target_resources_sha256=upgrade.digest(candidate))
        if "release_bridge_sha256" in context:
            plan["release_bridge_sha256"] = context["release_bridge_sha256"]
        transition.validate_plan(plan)
        transition.verify_lineage(self.root, transition.read_chain(self.root), plan)
        return plan

    def _admit_existing(self, plan):
        context = self._context()
        if (context["history"] != plan["history"] or context["admission"] != plan["admission"]
                or context.get("release_bridge_sha256") != plan.get("release_bridge_sha256")):
            raise tx.RecoveryRequired("authenticated profile inputs changed")
        profile, projection = self._resource_profile(context)
        if upgrade.digest(projection) != plan[("source" if profile == plan["source"] else "target") + "_resources_sha256"]:
            raise tx.RecoveryRequired("profile resource projection differs")
        return plan

    def observe(self):
        context = self._context()
        profile, projection = self._resource_profile(context)
        loaded = []
        for name, adapter in self.adapters.items():
            try:
                states = adapter.maintenance_snapshot(allow_reload=True)
                active = states[services.API] == "active"
                scheduler = adapter.profile_runtime_snapshot(api_active=active, allow_reload=name != profile)
            except tx.RecoveryRequired:
                continue
            loaded.append((name, active, scheduler))
        if len(loaded) != 1:
            raise tx.RecoveryRequired("loaded API profile is not uniquely settled")
        name, active, scheduler = loaded[0]
        if active and name != profile:
            raise tx.RecoveryRequired("active API and file profile differ")
        health = self.health(name) if active else False
        if type(health) is not bool:
            raise tx.RecoveryRequired("profile HTTPS health unconfirmed")
        return {"resource_profile": profile, "loaded_profile": name, "api_active": active,
                "scheduler": scheduler, "history": context["history"], "health": health,
                "admission_sha256": resources.binding(context["admission"]),
                "resources_sha256": upgrade.digest(projection)}

    def _effect(self, plan, phase):
        row = transition.validate_receipt(tx.read_json(self.root / transition.RECEIPT), plan)
        if row["status"] != "RUNNING" or row["phase"] != phase:
            raise tx.RecoveryRequired("profile effect has no durable intent")
        source, target = self.adapters[plan["source"]], self.adapters[plan["target"]]
        baseline = row["scheduler"]
        if phase == "STOP_API":
            return source.profile_stop_api(baseline)
        if phase == "CHANGE_RESOURCES":
            source.verify_profile_runtime_continuity(baseline, api_active=False)
            context = self._context()
            self._admit_existing(plan)
            changed = resources.change_dropin(self.release, self.directory, self.root, self._ownership(context),
                enable=plan["target"] == "mcp", **context["options"])
            return upgrade.digest(changed) == plan["target_resources_sha256"]
        if phase == "RELOAD_UNITS":
            return source.profile_reload_to(target, baseline)
        if phase == "START_API":
            return target.profile_start_api(baseline)
        raise ValueError("unexpected profile effect")

    def _effects(self, plan):
        return {phase: lambda phase=phase: self._effect(plan, phase) for phase in transition.PHASES[:-1]}

    def execute(self, plan, *, confirm, expected_plan_sha256, expected_previous_sha256=None):
        self._require_effects()
        plan = deepcopy(plan)
        return transition.execute(self.root, plan, confirm=confirm, expected_plan_sha256=expected_plan_sha256,
            expected_previous_sha256=expected_previous_sha256,
            admit=lambda: self._plan_locked(source=plan["source"], target=plan["target"]),
            observe=self.observe, effects=self._effects(plan))

    def reconcile_files(self, plan, *, confirm, expected_receipt_sha256):
        """Resolve only a recorded uncertain drop-in intent with API stopped."""
        self._require_effects()
        if confirm != "MCP_PROFILE_RECONCILE_FILES":
            raise ValueError("explicit profile file reconciliation required")
        plan = deepcopy(plan)
        with tx.exclusive(self.root):
            row = transition.validate_receipt(tx.read_json(self.root / transition.RECEIPT), plan)
            if (upgrade.digest(row) != expected_receipt_sha256
                    or row["status"] not in ("RUNNING", "RECOVERY_REQUIRED")
                    or row["phase"] != "CHANGE_RESOURCES"):
                raise tx.RecoveryRequired("profile file recovery intent differs")
            context = self._context()
            if (context["history"] != plan["history"] or context["admission"] != plan["admission"]
                    or context.get("release_bridge_sha256") != plan.get("release_bridge_sha256")):
                raise tx.RecoveryRequired("profile file recovery inputs differ")
            self.adapters[plan["source"]].verify_profile_runtime_continuity(
                row["scheduler"], api_active=False, allow_reload=True)
            projection = resources.reconcile_dropin(self.release, self.directory, self.root,
                self._ownership(context), **context["options"])
            digest = upgrade.digest(projection)
            if digest not in (plan["source_resources_sha256"], plan["target_resources_sha256"]):
                raise tx.RecoveryRequired("reconciled profile files differ")
            return projection

    def complete(self, plan, *, confirm, expected_receipt_sha256):
        self._require_effects()
        plan = deepcopy(plan)
        return transition.complete_interrupted(self.root, plan, confirm=confirm,
            expected_receipt_sha256=expected_receipt_sha256,
            admit=lambda: self._admit_existing(plan), observe=self.observe, effects=self._effects(plan))
