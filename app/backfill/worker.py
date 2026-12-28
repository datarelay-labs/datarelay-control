"""Backfill worker — operational replay via StreamRunner (checkpoint-safe)."""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import datetime

from sqlalchemy.orm import Session

from app.backfill.repository import get_backfill_job, save_job, stage_progress_event
from app.backfill.runtime import BackfillRuntimeCoordinator
from app.backfill.window_reader import read_window
from app.database import utcnow
from app.runners.stream_loader import load_stream_context
from app.runners.stream_runner import StreamRunner


def _parse_iso_dt(raw: str) -> datetime:
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def _incomplete_message(
    outcome: str,
    *,
    nothing_sent: bool,
    failed: int,
    failed_routes: int,
    withheld_routes: int,
    unavailable_routes: int,
    dynamic_failures: int,
) -> str:
    """Tell the operator what kept a backfill from delivering everything, and where to look."""

    if outcome == "skipped_lock":
        return "The Stream was busy with another run, so the backfill did not run. Try again."
    reasons: list[str] = []
    if withheld_routes:
        reasons.append(
            f"A policy kept the events back on {withheld_routes} Route(s); see Quarantine and Violations in Governance."
        )
    if failed_routes:
        reasons.append(f"Delivery failed on {failed_routes} Route(s); see Logs for the reason.")
    if unavailable_routes:
        reasons.append(f"{unavailable_routes} Route(s) could not be used because the Route or its Destination is off.")
    if dynamic_failures:
        reasons.append(f"Delivery failed on {dynamic_failures} dynamic Route(s); see Logs for the reason.")
    if not reasons:
        reasons.append(f"{failed} event(s) did not reach a Destination; see Logs for the reason.")
    return " ".join(["Nothing was delivered." if nothing_sent else "Not everything was delivered.", *reasons])


class BackfillWorker:
    """Runs operator replay in-process; commits short transactions for job metadata."""

    def __init__(self, db: Session, coordinator: BackfillRuntimeCoordinator) -> None:
        self._db = db
        self._coord = coordinator

    def request_cancel(self, job_id: int) -> None:
        self._coord.request_cancel(int(job_id))

    def emit_event(
        self,
        *,
        backfill_job_id: int,
        stream_id: int,
        event_type: str,
        level: str,
        message: str,
        progress_json: dict | None = None,
        error_code: str | None = None,
    ) -> None:
        stage_progress_event(
            self._db,
            backfill_job_id=int(backfill_job_id),
            stream_id=int(stream_id),
            event_type=str(event_type),
            level=str(level),
            message=str(message),
            progress_json=progress_json,
            error_code=error_code,
        )
        self._db.commit()

    def start_job(self, job_id: int) -> None:
        """Delegates to replay execution when a time window is present."""

        if not self._coord.claim_job_owner(int(job_id)):
            return
        try:
            job = get_backfill_job(self._db, int(job_id))
            if job is None:
                return
            opts = job.runtime_options_json or {}
            if opts.get("start_time") and opts.get("end_time"):
                self.run_replay_job(int(job_id))
            else:
                self.run_dry_lifecycle(int(job_id))
        finally:
            self._coord.release_job_owner(int(job_id))

    def run_replay_job(self, job_id: int) -> None:
        """Fetch → map → enrich → routes → destinations via StreamRunner; never advances production checkpoint."""

        job = get_backfill_job(self._db, int(job_id))
        if job is None or job.status not in ("RUNNING", "CANCELLING"):
            return
        if self._coord.is_cancel_requested(int(job_id)) or job.status == "CANCELLING":
            self._cancel_terminal(job_id, int(job.stream_id))
            return

        opts = job.runtime_options_json or {}
        try:
            start_dt = _parse_iso_dt(str(opts["start_time"]))
            end_dt = _parse_iso_dt(str(opts["end_time"]))
        except (KeyError, TypeError, ValueError) as exc:
            self._fail_job(job_id, job.stream_id, f"invalid backfill window: {exc}")
            return

        if start_dt >= end_dt:
            self._fail_job(job_id, job.stream_id, "start_time must be before end_time")
            return

        dry_run = bool(opts.get("dry_run"))
        stream_id = int(job.stream_id)
        self.emit_event(
            backfill_job_id=int(job_id),
            stream_id=stream_id,
            event_type="replay_started",
            level="INFO",
            message="Operational replay started (StreamRunner)",
            progress_json={"dry_run": dry_run},
        )

        try:
            base = load_stream_context(self._db, stream_id, require_enabled_stream=False)
        except ValueError as exc:
            self._fail_job(job_id, stream_id, str(exc))
            return

        ctx = replace(
            base,
            persist_checkpoint=False,
            backfill_job_id=int(job_id),
            replay_start=start_dt,
            replay_end=end_dt,
            dry_run=dry_run,
        )

        runner = StreamRunner()
        try:
            window = read_window(
                lambda page_ctx: runner.run(page_ctx, db=self._db),
                ctx,
                cancelled=lambda: self._coord.is_cancel_requested(int(job_id)),
            )
        except Exception as exc:  # pragma: no cover - surfaced to job row
            self._fail_job(job_id, stream_id, str(exc))
            return

        if self._coord.is_cancel_requested(int(job_id)):
            self._cancel_terminal(job_id, stream_id)
            return

        job2 = get_backfill_job(self._db, int(job_id))
        if job2 is None:
            return
        if job2.status == "CANCELLING" or self._coord.is_cancel_requested(int(job_id)):
            self._cancel_terminal(job_id, stream_id)
            return
        if job2.status != "RUNNING":
            return

        summary = window.summary
        outcome = str(summary.get("outcome") or "")
        ex = int(summary.get("extracted_event_count") or 0)
        sent = int(summary.get("delivered_batch_event_count") or 0)
        skipped = int(summary.get("skipped_delivery_count") or 0)
        failed = max(0, ex - sent - skipped)
        failed_routes = int(summary.get("route_delivery_failure_count") or 0)
        successful_routes = int(summary.get("route_delivery_success_count") or 0)
        withheld_routes = int(summary.get("policy_withheld_route_count") or 0)
        unavailable_routes = int(summary.get("backfill_unavailable_route_count") or 0)
        dynamic_failures = int(summary.get("backfill_dynamic_failure_count") or 0)
        confirmed = summary.get("backfill_confirmed_route_event_count")
        # Why fewer events than expected were sent; without these the operator only sees zeros (F-1503).
        duplicates = int((summary.get("dedup_summary") or {}).get("duplicate_events") or 0)
        outside_window = int(summary.get("events_outside_window") or 0)
        # A policy that keeps events back is a decision, not a failed delivery (BFS F-1606).
        held = failed if withheld_routes and not (failed_routes or unavailable_routes or dynamic_failures) else 0
        failed -= held
        incomplete = (
            outcome not in ("completed", "no_events", "dry_run")
            or (outcome == "completed" and (
                failed > 0 or failed_routes > 0 or withheld_routes > 0
                or unavailable_routes > 0 or dynamic_failures > 0
                or bool(summary.get("partial_success"))
            ))
        )
        if incomplete:
            result_status = "partial_failure" if sent or successful_routes or confirmed else "failed"
            if outcome not in ("completed", ""):
                result_status = outcome
            message = _incomplete_message(
                outcome,
                nothing_sent=result_status == "failed",
                failed=failed,
                failed_routes=failed_routes,
                withheld_routes=withheld_routes,
                unavailable_routes=unavailable_routes,
                dynamic_failures=dynamic_failures,
            )
        else:
            result_status = outcome
            message = None
        if window.unread_reason:
            # The rest of the window is missing at the Destinations, so this is no completed backfill (F-2816).
            until = f" It was read up to {window.read_until:%Y-%m-%d %H:%M:%S} UTC." if window.read_until else ""
            unread = (
                f"The window was not read to its end. {window.unread_reason}{until} "
                "Run a backfill for the remaining time, or use shorter windows."
            )
            message = f"{message} {unread}" if message else unread
            if not incomplete:
                incomplete = True
                result_status = "window_not_read"

        merged = copy.deepcopy(job2.progress_json or {})
        merged.update(
            {
                "phase": "failed" if incomplete else "completed",
                "stream_outcome": outcome,
                "extracted_event_count": ex,
                "delivered_batch_event_count": sent,
            }
        )
        job2.progress_json = merged
        job2.delivery_summary_json = {
            "status": result_status,
            "sent": sent,
            "failed": failed,
            "held": held,
            "skipped": skipped,
            "duplicates": duplicates,
            "outside_window": outside_window,
            "failed_routes": failed_routes,
            "successful_routes": successful_routes,
            "withheld_routes": withheld_routes,
            "unavailable_routes": unavailable_routes,
            "dynamic_failures": dynamic_failures,
            "confirmed_route_events": confirmed,
            "pages": window.pages,
            "read_until": window.read_until.isoformat() if window.read_until else None,
        }
        if incomplete:
            job2.status = "FAILED"
            job2.failed_at = utcnow()
            job2.error_summary = message
        else:
            job2.status = "COMPLETED"
            job2.completed_at = utcnow()
            job2.error_summary = None
        save_job(self._db, job2)
        self.emit_event(
            backfill_job_id=int(job_id),
            stream_id=stream_id,
            event_type="job_failed" if incomplete else "replay_completed",
            level="ERROR" if incomplete else "INFO",
            message=message or "Operational replay completed",
            progress_json=job2.delivery_summary_json,
            error_code="REPLAY_FAILED" if incomplete else None,
        )

    def _fail_job(self, job_id: int, stream_id: int, message: str) -> None:
        job = get_backfill_job(self._db, int(job_id))
        if job is None:
            return
        if job.status not in ("RUNNING", "CANCELLING"):
            return
        job.status = "FAILED"
        job.failed_at = utcnow()
        job.error_summary = message[:8000]
        save_job(self._db, job)
        self.emit_event(
            backfill_job_id=int(job_id),
            stream_id=int(stream_id),
            event_type="job_failed",
            level="ERROR",
            message=message[:512],
            error_code="REPLAY_FAILED",
        )

    def _cancel_terminal(self, job_id: int, stream_id: int) -> None:
        """Worker ack: RUNNING/CANCELLING → CANCELLED."""

        job = get_backfill_job(self._db, int(job_id))
        if job is None:
            return
        if job.status not in ("RUNNING", "CANCELLING"):
            return
        job.status = "CANCELLED"
        if job.completed_at is None:
            job.completed_at = utcnow()
        save_job(self._db, job)
        self.emit_event(
            backfill_job_id=int(job_id),
            stream_id=int(stream_id),
            event_type="job_cancelled",
            level="INFO",
            message="Replay cancelled before completion",
        )
        self._coord.clear_job_session(int(job_id))

    def run_dry_lifecycle(self, job_id: int) -> None:
        """Legacy no-op chunk markers when no replay window is configured."""

        job = get_backfill_job(self._db, int(job_id))
        if job is None or job.status not in ("RUNNING", "CANCELLING"):
            return
        if self._coord.is_cancel_requested(int(job_id)) or job.status == "CANCELLING":
            self._cancel_terminal(job_id, int(job.stream_id))
            return

        stream_id = int(job.stream_id)

        self.emit_event(
            backfill_job_id=int(job_id),
            stream_id=stream_id,
            event_type="chunk_started",
            level="INFO",
            message="Dry-run chunk started",
            progress_json={"chunk_index": 0},
        )

        self.emit_event(
            backfill_job_id=int(job_id),
            stream_id=stream_id,
            event_type="checkpoint_snapshot_used",
            level="INFO",
            message="Using immutable checkpoint snapshot captured at job creation",
            progress_json={"source": "checkpoint_snapshot_json"},
        )

        self.emit_event(
            backfill_job_id=int(job_id),
            stream_id=stream_id,
            event_type="chunk_completed",
            level="INFO",
            message="Dry-run chunk completed",
            progress_json={"chunk_index": 0},
        )

        job = get_backfill_job(self._db, int(job_id))
        if job is None:
            return
        if job.status == "CANCELLING" or self._coord.is_cancel_requested(int(job_id)):
            self._cancel_terminal(job_id, stream_id)
            return
        if job.status != "RUNNING":
            return

        merged = copy.deepcopy(job.progress_json or {})
        merged.update({"phase": "running", "chunk_index": 0, "chunks_done": 1})
        job.progress_json = merged

        opts = job.runtime_options_json or {}
        if bool(opts.get("dry_run_complete")):
            job.status = "COMPLETED"
            job.completed_at = utcnow()
            save_job(self._db, job)
            self.emit_event(
                backfill_job_id=int(job_id),
                stream_id=stream_id,
                event_type="job_completed",
                level="INFO",
                message="Dry-run completed",
                progress_json={"dry_run": True},
            )
        else:
            save_job(self._db, job)
