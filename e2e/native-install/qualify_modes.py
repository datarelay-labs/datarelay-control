"""Fresh and external DB installed-host scenarios for a signed test candidate.

Invoked only after the hosted qualification entrypoint verifies both bundles,
run identity, unused product host, and commit. No arbitrary endpoint or SQL
input is accepted. All fixtures belong to the disposable runner.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile

from qualification_artifacts import VERSIONS, identity
from qualify_initial import operator_call, fixture_snapshot, require, root_binding, run
from qualify_removal import assert_removed_runtime, package_binding, EVIDENCE

EXTERNAL_DB="native_qual_external"
EXTERNAL_ROLE="native_qual_app"
FRESH_PACKAGES={"postgresql","postgresql-16","nginx","nginx-common","nginx-core",
                "nginx-full","nginx-light","nginx-extras"}


def checked(args, *, data=None, timeout=180):
    # No SQL, password, URL or output from fixture provisioning is logged.
    p=subprocess.run(args,input=data,text=True,capture_output=True,timeout=timeout,
        env={"PATH":"/usr/sbin:/usr/bin:/sbin:/bin","LC_ALL":"C","DEBIAN_FRONTEND":"noninteractive"})
    require(p.returncode==0,"hosted fixture command failed: "+Path(args[0]).name)
    return p.stdout.strip()


def main_sql(sql, database="postgres"):
    require(database in ("postgres",EXTERNAL_DB),"unexpected fixture catalog")
    return checked(["runuser","-u","postgres","--","psql","--cluster","16/main",
        "-XAtq","-v","ON_ERROR_STOP=1","-d",database],data=sql)


def fresh_removals(text):
    names=[]
    for line in text.splitlines():
        fields=line.split()
        if not fields:
            continue
        if fields[0] in ("Inst","Conf"):
            raise RuntimeError("fresh fixture APT would install or configure packages")
        if fields[0] in ("Purg","Remv"):
            require(len(fields)>=2,"invalid fixture APT simulation")
            name=fields[1].split(":")[0]
            require(name in FRESH_PACKAGES,"fresh fixture has unrelated package dependency")
            names.append(name)
    require(len(set(names))==len(names),"duplicate fixture removal")
    return set(names)


def prepare_fresh():
    identity()
    require(os.geteuid()==0,"fresh hosted fixture requires root")
    require(not os.path.lexists("/opt/datarelay-control") and not os.path.lexists(EVIDENCE),
            "existing installation")
    # Never reset an unidentified or nonempty host database, even in CI.
    rows=checked(["pg_lsclusters","--no-header"]).splitlines()
    require(len(rows)==1,"unexpected preinstalled cluster inventory")
    fields=rows[0].split()
    require(len(fields)>=7 and fields[:3]==["16","main","5432"] and fields[5]=="/var/lib/postgresql/16/main",
            "unexpected preinstalled cluster identity")
    if fields[3]=="down":
        checked(["pg_ctlcluster","16","main","start"])
    else:
        require(fields[3]=="online","unexpected preinstalled cluster status")
    catalog=json.loads(main_sql("""SELECT json_build_object(
      'data',current_setting('data_directory'),
      'databases',(SELECT array_agg(datname ORDER BY datname) FROM pg_database),
      'roles',(SELECT array_agg(rolname ORDER BY rolname) FROM pg_roles WHERE rolname !~ '^pg_'),
      'other_clients',(SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' AND pid<>pg_backend_pid()));"""))
    require(catalog=={"data":"/var/lib/postgresql/16/main","databases":["postgres","template0","template1"],
                      "roles":["postgres"],"other_clients":0},"preinstalled database is not an empty runner fixture")
    require(main_sql("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r','p','v','m','f');")=="0",
            "preinstalled runner database contains user objects")
    require(not list(Path("/etc/nginx/conf.d").glob("*.conf")) and
            {p.name for p in Path("/etc/nginx/sites-enabled").iterdir()}<={"default"},
            "fresh runner has unexpected nginx configuration")
    # The fresh case deliberately uses an independent VM. The only allowed
    # removals are the runner's PostgreSQL server/nginx packages, never
    # autoremove or additional system packages.
    names=[]
    for name in sorted(FRESH_PACKAGES):
        p=subprocess.run(["dpkg-query","-W","-f=${db:Status-Status}",name],capture_output=True,text=True)
        if p.returncode==0 and p.stdout=="installed":
            names.append(name)
    require("postgresql-16" in names and "nginx" in names,"runner image differs from expected fixture")
    cmd=["apt-get","--no-auto-remove","purge",*names]
    require(fresh_removals(checked(["apt-get","-s",*cmd[1:]]))==set(names),
            "fresh fixture simulation differs")
    checked([*cmd,"-y"],timeout=600)
    require(shutil.which("nginx") is None and not Path("/usr/lib/postgresql/16/bin/postgres").exists(),
            "fresh server packages still present")
    require(not checked(["pg_lsclusters","--no-header"]),"fresh PostgreSQL cluster still present")


def plan_install(operator,base,mode):
    with tempfile.TemporaryDirectory(prefix="native-qualification-mode-") as tmp:
        args=operator.parser().parse_args(["status",*base])
        payload,doc,workspace,trust=operator.verify_bundle(args.bundle,Path(tmp)/"bundle",args)
        plan=operator.install_plan.fresh_host_plan(payload,workspace,http=18080,https=18443,
            pg=55433,server_name="_",mode=mode)
        return plan,operator.host.plan_digest(plan)


def install_and_admit(operator,base,plan_sha,mode):
    operator_call(operator,base,"install","--database-mode",mode,"--confirm","INSTALL",
        "--expected-plan-sha256",plan_sha,effect=True)
    operator_call(operator,base,"status",expected="ALREADY_INSTALLED")
    binding=root_binding()
    operator_call(operator,base,"status",expected="ALREADY_INSTALLED")
    require(root_binding()==binding,"same-version admission changed host receipts")
    require(operator.host.nginx.verify_https(port=18443,server_name="_",
        cert=Path("/opt/datarelay-control/.install-tls.crt"),password=None),"HTTPS health failed")


def qualify_fresh(operator,base,record):
    prepare_fresh()
    plan,sha=plan_install(operator,base,"dedicated")
    packages={row["package"].split(":")[0] for row in plan["packages"]}
    require({"nginx","postgresql-16"}<=packages,"fresh plan omitted required server packages")
    install_and_admit(operator,base,sha,"dedicated")
    rows=checked(["pg_lsclusters","--no-header"]).splitlines()
    require(len(rows)==1 and rows[0].split()[:4]==["16","drcontrol","55433","online"],
            "fresh install created unexpected cluster")
    record("fresh-install",required_server_packages_installed=True,
           no_implicit_main_cluster=True,same_version_unchanged=True,https_verified=True)


def external_identity():
    return json.loads(main_sql("""SELECT json_build_object(
      'system_identifier',(SELECT system_identifier::text FROM pg_control_system()),
      'database_oid',(SELECT oid::int8 FROM pg_database WHERE datname=current_database()),
      'role_oid',(SELECT oid::int8 FROM pg_roles WHERE rolname='native_qual_app'),
      'restricted',(SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) AND rolcanlogin
        FROM pg_roles WHERE rolname='native_qual_app'),
      'extension',EXISTS(SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements'),
      'revision',(SELECT version_num FROM public.alembic_version),
      'marker',(SELECT marker FROM public.native_qualification_external_probe));""",EXTERNAL_DB))


@contextmanager
def external_fixture():
    identity()
    require(os.geteuid()==0,"external hosted fixture requires root")
    require(not os.path.lexists("/opt/datarelay-control") and not os.path.lexists(EVIDENCE),
            "existing installation")
    observed=json.loads(main_sql("""SELECT json_build_object(
      'data',current_setting('data_directory'),'port',current_setting('port')::int,
      'db_exists',EXISTS(SELECT 1 FROM pg_database WHERE datname='native_qual_external'),
      'role_exists',EXISTS(SELECT 1 FROM pg_roles WHERE rolname='native_qual_app'));"""))
    require(observed=={"data":"/var/lib/postgresql/16/main","port":5432,"db_exists":False,
                       "role_exists":False},"external fixture identity differs")
    password=secrets.token_urlsafe(32)
    # Generated URL-safe password; SQL travels on stdin, never argv.
    main_sql("CREATE ROLE native_qual_app LOGIN PASSWORD '"+password+
        "' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; "
        "\nCREATE DATABASE native_qual_external OWNER native_qual_app ENCODING 'UTF8' TEMPLATE template0;")
    main_sql("CREATE EXTENSION pg_stat_statements;",EXTERNAL_DB)
    with tempfile.TemporaryDirectory(prefix="native-external-fixture-") as tmp:
        path=Path(tmp)/"database-url"
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w") as stream:
            stream.write(f"postgresql://{EXTERNAL_ROLE}:{password}@127.0.0.1:5432/{EXTERNAL_DB}\n")
        yield path
    # Keep the DB and role for post-purge observation; the runner itself
    # is ephemeral. Do not execute the generated DBA handoff.


def qualify_external(operator,base,record):
    with external_fixture() as url_file:
        base=[*base,"--database-url-file",str(url_file)]
        before=fixture_snapshot()
        plan,sha=plan_install(operator,base,"external")
        operator.host.packages.planner.validate_mode_actions(plan["packages"],"external")
        install_and_admit(operator,base,sha,"external")
        packages=package_binding()
        require(fixture_snapshot()==before,"external installation changed unrelated resources")
        require(not any(row[:2]==["16","drcontrol"] for row in
                    (line.split() for line in checked(["pg_lsclusters","--no-header"]).splitlines())),
                "external install created dedicated cluster")
        main_sql("SET ROLE native_qual_app; CREATE TABLE public.native_qualification_external_probe(marker text NOT NULL); "
            "INSERT INTO public.native_qualification_external_probe VALUES ('retained');",EXTERNAL_DB)
        snapshot=external_identity()
        require(snapshot["restricted"] and snapshot["extension"] and snapshot["revision"] and snapshot["marker"]=="retained",
                "external database postconditions differ")
        record("external-db-install",restricted_role=True,no_dedicated_cluster=True,https_verified=True)
        plan=operator_call(operator,base,"uninstall-plan",expected="PLANNED")
        require(plan["mode"]=="external" and plan["keep_database"],"external uninstall plan differs")
        operator_call(operator,base,"uninstall","--confirm","UNINSTALL","--expected-plan-sha256",
            plan["uninstall_plan_sha256"],effect=True,expected="UNINSTALLED")
        assert_removed_runtime()
        require(external_identity()==snapshot and fixture_snapshot()==before,"external uninstall changed retained database")
        record("external-db-uninstall",external_db_unchanged=True)
        purge=operator_call(operator,base,"purge-plan",expected="PLANNED")
        handoff=purge["external_dba"]
        require(purge["cluster"] is None and handoff["database"]==EXTERNAL_DB
                and handoff["role"]==EXTERNAL_ROLE and handoff["dba_only"] is True,
                "external purge handoff differs")
        result=operator_call(operator,base,"purge","--confirm-purge",socket.gethostname(),"--writers-quiesced",
            "--expected-plan-sha256",purge["purge_plan_sha256"],effect=True,expected="PURGED")
        require(result["external_database_retained"] and result["os_packages_retained"],"external purge result differs")
        assert_removed_runtime()
        require(external_identity()==snapshot and fixture_snapshot()==before and package_binding()==packages,
                "external purge changed database or shared package inventory")
        record("external-db-purge",external_db_unchanged=True,dba_handoff_only=True)


def qualify_mode(operator,base,scenario,record):
    if scenario=="fresh":
        return qualify_fresh(operator,base,record)
    if scenario=="external-db":
        return qualify_external(operator,base,record)
    raise ValueError("unexpected qualification scenario")
