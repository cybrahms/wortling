"""Read-only operational signals. Never return capture text or provider bodies."""

import os
import time
from collections import Counter
from datetime import UTC, datetime, timedelta

import httpx

from wortling import alerts
from wortling.config import Settings
from wortling.db import Database
from wortling.llm.client import LLMClient

# A probe that fails once is not a statement that the provider is broken. Eight
# weeks of the watchdog's own log hold thirteen `provider_probe_failed` entries,
# and the two anybody chased were a `ReadTimeout` and a `RemoteProtocolError`
# that answered 200 on the very next snapshot: one attempt turned a dropped
# connection into a crew todo with nothing in it to fix.
#
# Three attempts fit inside the monitor's sixty-second budget for this call. The
# first keeps the twenty seconds a genuinely slow `/models` has always had; the
# retries are short because a transient failure is a connection that died, not a
# service thinking about the question for a while.
PROBE_ATTEMPTS = 3
PROBE_RETRY_TIMEOUT_SECONDS = 5.0
PROBE_RETRY_BACKOFF_SECONDS = 0.5


def build_sha() -> str | None:
    """Which commit this process was built from, or None when it cannot say.

    `scripts/build.sh` passes BUILD_SHA as the build arg, and the Dockerfile
    carries it into the image as `WORTLING_BUILD_SHA`, which is what the API
    already reports at `GET /v1/health`. `BUILD_SHA` is read too so that a
    deployment setting it in the container's own environment also answers.

    The Dockerfile's default, "development", is an image nobody labelled, and
    reporting that word would have the watchdog compare a revision git resolves
    to nothing. An unlabelled build is unknown, which is the truth.
    """
    for name in ("WORTLING_BUILD_SHA", "BUILD_SHA"):
        value = (os.environ.get(name) or "").strip()
        if value and value != "development":
            return value
    return None


def operational_status(settings: Settings, *, probe_provider=False, transport=None) -> dict:
    timestamp = datetime.now(UTC)
    issues = []
    # Which commit this process is. scripts/build.sh labels the image, and the
    # host watchdog compares this answer with the checkout: a service that
    # cannot say what it is cannot be told it is behind.
    metrics = {"build_sha": build_sha()}

    def age(value):
        return (timestamp - datetime.fromisoformat(value)).total_seconds()

    try:
        metrics["worker_heartbeat_age_seconds"] = round(
            timestamp.timestamp() - (settings.data_dir / "worker-heartbeat").stat().st_mtime
        )
        if metrics["worker_heartbeat_age_seconds"] > 900:
            issues.append("worker_heartbeat_stale")
    except FileNotFoundError:
        issues.append("worker_heartbeat_missing")
    try:
        with Database(settings.data_dir).connect() as conn:
            jobs = conn.execute(
                "SELECT j.status,j.next_attempt_at,j.lease_until,c.user_id "
                "FROM jobs j JOIN captures c ON c.id=j.capture_id"
            ).fetchall()
            metrics["jobs"] = dict(Counter(row["status"] for row in jobs))
            metrics["last_llm_success_at"] = conn.execute(
                "SELECT max(created_at) FROM llm_calls WHERE outcome='ok'"
            ).fetchone()[0]
            metrics["llm_outcomes_last_hour"] = dict(
                conn.execute(
                    "SELECT outcome,count(*) FROM llm_calls WHERE created_at>=? GROUP BY outcome",
                    ((timestamp - timedelta(hours=1)).isoformat(),),
                ).fetchall()
            )
            overdue = [
                row
                for row in jobs
                if row["status"] == "pending" and age(row["next_attempt_at"]) > 900
            ]
            metrics["overdue_pending_jobs"] = len(overdue)
            if overdue:
                issues.append("pending_jobs_overdue")
            if any(row["status"] == "failed" for row in jobs):
                issues.append("failed_jobs")
            if any(
                row["status"] == "running"
                and (not row["lease_until"] or age(row["lease_until"]) > 0)
                for row in jobs
            ):
                issues.append("running_job_lease_expired")
            # An open alert is a standing issue only while it still says
            # something about now: a transient kind past its horizon expired on
            # its own, and the row stays as history. Counting every open row is
            # how one rejected request became a liveness issue for two days.
            metrics["unacknowledged_alerts"] = alerts.standing(conn, at=timestamp)
            if metrics["unacknowledged_alerts"]:
                issues.append("application_alerts_unacknowledged")
            open_records = dict(
                conn.execute(
                    "SELECT kind,count(*) FROM alerts WHERE acknowledged_at IS NULL GROUP BY kind"
                ).fetchall()
            )
            metrics["expired_alerts"] = {
                kind: count - metrics["unacknowledged_alerts"].get(kind, 0)
                for kind, count in open_records.items()
                if count - metrics["unacknowledged_alerts"].get(kind, 0)
            }
            backup = conn.execute(
                "SELECT created_at FROM backup_runs WHERE status='complete' "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            metrics["backup_age_seconds"] = round(age(backup[0])) if backup else None
            if not backup or age(backup[0]) > 30 * 3600:
                issues.append("backup_missing_or_stale")
            states = {row["user_id"]: row for row in conn.execute("SELECT * FROM scheduler_state")}
            overdue_syncs = 0
            for user in settings.users:
                collection = settings.data_dir / "collections" / user.id / "collection.anki2"
                if collection.exists():
                    state = states.get(user.id)
                    if not state or age(state["next_sync_at"]) > 1800:
                        overdue_syncs += 1
            metrics["overdue_syncs"] = overdue_syncs
            if overdue_syncs:
                issues.append("scheduled_sync_overdue")
    except Exception:
        # Exception text can include data. The host monitor still sees a failed probe.
        issues.append("database_probe_failed")
    if probe_provider:
        attempts = 0
        try:
            token = LLMClient(settings, Database(settings.data_dir)).configured_token()
            url = settings.llm.base_url.rstrip("/") + "/models"
            headers = {"Authorization": "Bearer " + token}
            with httpx.Client(transport=transport, timeout=20) as client:
                for attempt in range(1, PROBE_ATTEMPTS + 1):
                    attempts = attempt
                    try:
                        response = client.get(
                            url,
                            headers=headers,
                            timeout=20 if attempt == 1 else PROBE_RETRY_TIMEOUT_SECONDS,
                        )
                        break
                    except httpx.TransportError:
                        # A connection that died before it answered says nothing
                        # about the provider yet: a fresh one usually answers.
                        if attempt == PROBE_ATTEMPTS:
                            raise
                        time.sleep(PROBE_RETRY_BACKOFF_SECONDS * attempt)
            metrics["provider_http_status"] = response.status_code
            if attempts > 1:
                metrics["provider_probe_attempts"] = attempts
            if not response.is_success:
                issues.append("provider_auth_or_availability_failed")
            else:
                available = {model["id"] for model in response.json()["data"]}
                if set(settings.llm.models.values()) - available:
                    issues.append("configured_models_unavailable")
        except Exception as exc:
            # The kind of failure, and only the kind: a crew member woken by
            # "provider_probe_failed" had to exec into the container to learn
            # whether it was a timeout, a DNS answer or a refused connection,
            # because this handler threw the reason away. The class name is
            # enough to tell those apart and cannot carry a response body or a
            # token, which the message can.
            metrics["provider_probe_error"] = type(exc).__name__
            if attempts:
                metrics["provider_probe_attempts"] = attempts
            issues.append("provider_probe_failed")
    return {
        "status": "degraded" if issues else "ok",
        "checked_at": timestamp.isoformat(),
        "issues": issues,
        "metrics": metrics,
    }
