import importlib.util
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from wortling.db import Database, now
from wortling.llm.client import LLMClient
from wortling.ops import operational_status
from wortling.worker import heartbeat


@pytest.fixture
def healthy(settings):
    db = Database(settings.data_dir)
    db.initialize(settings)
    heartbeat(settings)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO backup_runs(id,created_at,status,path) "
            "VALUES ('backup',?,'complete','/backup')",
            (now(),),
        )
    return settings, db


def test_idle_worker_is_healthy_and_dead_worker_is_detected(healthy):
    settings, _ = healthy
    assert operational_status(settings)["status"] == "ok"
    path = settings.data_dir / "worker-heartbeat"
    os.utime(path, (0, 0))
    assert "worker_heartbeat_stale" in operational_status(settings)["issues"]
    path.unlink()
    assert "worker_heartbeat_missing" in operational_status(settings)["issues"]


def test_the_worker_says_which_commit_it_runs(healthy, monkeypatch):
    """The deployment check is only as good as this answer.

    The Dockerfile carries the build gate's SHA in as WORTLING_BUILD_SHA, so
    reading BUILD_SHA here reports nothing for every image script/build.sh
    ever built, and an unlabelled default of "development" would have the
    watchdog compare a revision git cannot resolve.
    """
    settings, _ = healthy
    for name in ("WORTLING_BUILD_SHA", "BUILD_SHA"):
        monkeypatch.delenv(name, raising=False)
    assert operational_status(settings)["metrics"]["build_sha"] is None
    monkeypatch.setenv("WORTLING_BUILD_SHA", "c3f4db8")
    assert operational_status(settings)["metrics"]["build_sha"] == "c3f4db8"
    monkeypatch.setenv("WORTLING_BUILD_SHA", "development")
    assert operational_status(settings)["metrics"]["build_sha"] is None
    monkeypatch.setenv("BUILD_SHA", "71db329")
    assert operational_status(settings)["metrics"]["build_sha"] == "71db329"


@pytest.mark.parametrize(
    "status,issue",
    [
        ("pending", "pending_jobs_overdue"),
        ("running", "running_job_lease_expired"),
        ("failed", "failed_jobs"),
    ],
)
def test_queue_failures_page_even_with_a_live_worker(healthy, status, issue):
    from test_pipeline import capture

    settings, db = healthy
    cid = capture(settings, "Die Sitzung beginnt morgen.")
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    with db.connect() as conn:
        conn.execute(
            "UPDATE jobs SET status=?,next_attempt_at=?,lease_until=? WHERE capture_id=?",
            (status, old, old, cid),
        )
    report = operational_status(settings)
    assert issue in report["issues"]
    assert "Sitzung" not in str(report)


def test_application_alerts_backup_and_sync_failures(healthy):
    settings, db = healthy
    collection = settings.data_dir / "collections/test/collection.anki2"
    collection.parent.mkdir(parents=True)
    collection.touch()
    with db.connect() as conn:
        conn.execute("DELETE FROM backup_runs")
        conn.execute(
            "INSERT INTO alerts(kind,message,created_at) VALUES ('sync_failed','private',?)",
            (now(),),
        )
    report = operational_status(settings)
    assert set(report["issues"]) == {
        "application_alerts_unacknowledged",
        "backup_missing_or_stale",
        "scheduled_sync_overdue",
    }
    assert "private" not in str(report)


def test_an_uncleared_transient_alert_stops_counting_as_an_issue(healthy):
    """The two-day page. A `sync_failed` nobody acknowledged was a standing
    issue forever, so one request AnkiWeb rejected kept the watchdog red long
    after the sync worked again. A transient kind expires; the row stays as
    history and the operational check goes quiet."""
    settings, db = healthy
    stale = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO alerts(kind,message,created_at) VALUES ('sync_failed','refused',?)",
            (stale,),
        )
    report = operational_status(settings)
    assert "application_alerts_unacknowledged" not in report["issues"]
    assert report["metrics"]["unacknowledged_alerts"] == {}
    assert report["metrics"]["expired_alerts"] == {"sync_failed": 1}

    # A kind inside its horizon is still an issue, and the horizon is per kind:
    # an alert nobody taught a horizon for never expires on its own.
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO alerts(kind,message,created_at) VALUES ('circuit_breaker','review',?)",
            (stale,),
        )
        conn.execute(
            "INSERT INTO alerts(kind,message,created_at) VALUES ('write_failed','refused',?)",
            (now(),),
        )
    report = operational_status(settings)
    assert report["metrics"]["unacknowledged_alerts"] == {"circuit_breaker": 1, "write_failed": 1}
    assert "application_alerts_unacknowledged" in report["issues"]


def test_synthetic_key_is_required_without_hyper_fallback(healthy, monkeypatch):
    settings, db = healthy
    settings.llm.api_key_env = "SYNTHETIC_API_KEY"
    monkeypatch.delenv("SYNTHETIC_API_KEY", raising=False)
    monkeypatch.setenv("HYPER_API_KEY", "old-key")
    with pytest.raises(RuntimeError, match="SYNTHETIC_API_KEY"):
        LLMClient(settings, db).configured_token()
    monkeypatch.setenv("SYNTHETIC_API_KEY", "new-key")
    assert LLMClient(settings, db).configured_token() == "new-key"


@pytest.mark.parametrize(
    "status,issue",
    [
        (401, "provider_auth_or_availability_failed"),
        (429, "provider_auth_or_availability_failed"),
        (503, "provider_auth_or_availability_failed"),
        (200, "configured_models_unavailable"),
    ],
)
def test_provider_failures_are_visible_and_redacted(healthy, monkeypatch, status, issue):
    settings, _ = healthy
    settings.llm.api_key_env = "SYNTHETIC_API_KEY"
    monkeypatch.setenv("SYNTHETIC_API_KEY", "private-key")
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status, json={"data": [], "error": "private-body"})
    )
    report = operational_status(settings, probe_provider=True, transport=transport)
    assert issue in report["issues"]
    assert "private" not in str(report)


def test_a_transport_failure_says_what_kind_it_was(healthy, monkeypatch):
    """2026-11-11: the watchdog filed `provider_probe_failed` to the crew with no
    reason in it, and a crew member had to exec into the worker to discover the
    probe had failed once, transiently, while every run either side returned
    200. The exception was caught and thrown away. The class name is what tells
    a timeout from a refused connection, and unlike the message it cannot carry
    a response body or a token into a report read on a phone."""
    settings, _ = healthy
    settings.llm.api_key_env = "SYNTHETIC_API_KEY"
    monkeypatch.setenv("SYNTHETIC_API_KEY", "private-key")
    monkeypatch.setattr("wortling.ops.time.sleep", lambda _: None)

    def refuse(request):
        raise httpx.ConnectError("failed to reach sk-live-private-token")

    report = operational_status(
        settings, probe_provider=True, transport=httpx.MockTransport(refuse)
    )
    assert "provider_probe_failed" in report["issues"]
    assert report["metrics"]["provider_probe_error"] == "ConnectError"
    assert report["metrics"]["provider_probe_attempts"] == 3
    assert "private" not in str(report), "the reason must be a class, not a message"


def test_a_transient_probe_failure_is_retried_before_it_alarms(healthy, monkeypatch):
    """2026-12-09: the watchdog filed `provider_probe_failed` off one
    `RemoteProtocolError` and the next snapshot answered 200, so the crew got a
    todo with nothing in it to fix. A connection that died before it answered is
    worth another attempt, and a probe that needed one says so in its metrics
    rather than only in the log of whoever was watching."""
    settings, _ = healthy
    settings.llm.api_key_env = "SYNTHETIC_API_KEY"
    monkeypatch.setenv("SYNTHETIC_API_KEY", "private-key")
    monkeypatch.setattr("wortling.ops.time.sleep", lambda _: None)
    attempts = []

    def drop_the_first_connection(request):
        attempts.append(request)
        if len(attempts) == 1:
            raise httpx.RemoteProtocolError("server disconnected")
        models = [{"id": model} for model in settings.llm.models.values()]
        return httpx.Response(200, json={"data": models})

    report = operational_status(
        settings, probe_provider=True, transport=httpx.MockTransport(drop_the_first_connection)
    )
    assert report["issues"] == []
    assert report["metrics"]["provider_http_status"] == 200
    assert report["metrics"]["provider_probe_attempts"] == 2
    assert len(attempts) == 2


def test_a_provider_that_never_answers_still_alarms(healthy, monkeypatch):
    """The retries are bounded: a provider down for every attempt is still the
    finding it was, and the attempt count tells the reader it was not a blip."""
    settings, _ = healthy
    settings.llm.api_key_env = "SYNTHETIC_API_KEY"
    monkeypatch.setenv("SYNTHETIC_API_KEY", "private-key")
    monkeypatch.setattr("wortling.ops.time.sleep", lambda _: None)
    attempts = []

    def hang_up(request):
        attempts.append(request)
        raise httpx.ReadTimeout("read timed out")

    report = operational_status(
        settings, probe_provider=True, transport=httpx.MockTransport(hang_up)
    )
    assert "provider_probe_failed" in report["issues"]
    assert report["metrics"]["provider_probe_error"] == "ReadTimeout"
    assert report["metrics"]["provider_probe_attempts"] == 3
    assert len(attempts) == 3


def monitor_module():
    path = Path(__file__).resolve().parents[1] / "scripts/monitor.py"
    spec = importlib.util.spec_from_file_location("wortling_monitor", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_watchdog_files_a_crew_todo_and_rings_nobody(tmp_path):
    """The decision the harness made on 2026-10-21, now made by this watchdog:
    a queue item the crew reads, and a quiet phone. Two days of paging over one
    rejected AnkiWeb request is the other order's bill."""
    notify = monitor_module().notify
    state = tmp_path / "state.json"
    filed, pages = [], []
    clock = [10000]
    bad = {"issues": ["failed_jobs"], "metrics": {"jobs": {"failed": 1}}}
    good = {"issues": [], "metrics": {}}

    def filer(title, payload, key):
        filed.append((title, payload, key))

    for report, advance in [(bad, 0), (bad, 300), (bad, 3600), (good, 300), (good, 300)]:
        clock[0] += advance
        notify(report, state, filer=filer, sender=pages.append, clock=lambda: clock[0])

    assert pages == [], "the operator is not the crew's pager"
    assert [title for title, _, _ in filed] == ["wortling needs attention: failed_jobs"]
    assert filed[0][1]["issues"] == ["failed_jobs"]
    assert filed[0][1]["metrics"] == {"jobs": {"failed": 1}}
    # The instruction has to name the container form: run from a checkout, the
    # same probe reports a missing database and worker heartbeat that belong to
    # the checkout, so a crew member following the old wording read a degraded
    # report about a healthy station (2026-12-07, provider_probe_failed).
    instructions = filed[0][1]["instructions"]
    assert "docker exec" in instructions
    assert "ops-check --probe-provider" in instructions
    assert "uv run wortling ops-check" not in instructions
    # The recovery is history and goes in the state file, not on the queue: a
    # todo reading "operational checks are healthy" is a work item with no work.
    assert json.loads(state.read_text())["issues"] == []


def test_a_standing_incident_is_filed_once_a_day_not_once_a_run(tmp_path):
    notify = monitor_module().notify
    state = tmp_path / "state.json"
    filed = []
    clock = [10000]
    bad = {"issues": ["failed_jobs"], "metrics": {}}
    for advance in [0, 300, 300, 300, 86400]:
        clock[0] += advance
        notify(
            bad,
            state,
            filer=lambda *args: filed.append(args),
            sender=lambda _: None,
            clock=lambda: clock[0],
        )
    assert len(filed) == 2
    assert filed[0][2] != filed[1][2]


def test_a_queue_that_cannot_be_written_pages_instead(tmp_path):
    """The page survives only as the fallback: if the todo cannot be filed, the
    operator is the last reader there is."""
    notify = monitor_module().notify
    state = tmp_path / "state.json"
    pages = []

    def broken(title, payload, key):
        raise RuntimeError("sbpush: http 502")

    notify({"issues": ["failed_jobs"], "metrics": {}}, state, filer=broken, sender=pages.append)
    assert pages == ["wortling needs attention: failed_jobs"]
    assert state.exists()

    # Neither path working means nothing was recorded, and the state must not
    # claim the incident was filed, or the next run would stay silent.
    def also_broken(message):
        raise RuntimeError("delivery failed")

    with pytest.raises(RuntimeError):
        notify(
            {"issues": ["failed_jobs", "api_unreachable"], "metrics": {}},
            state,
            filer=broken,
            sender=also_broken,
        )
    assert json.loads(state.read_text())["issues"] == ["failed_jobs"]


def test_clock_error_is_named_in_seconds_not_relayed_as_the_vendors_words(monkeypatch):
    module = monitor_module()
    docker = _Docker(stdout=json.dumps({"issues": [], "metrics": {}}))
    monkeypatch.setattr(module.subprocess, "run", docker)
    monkeypatch.setattr(module.urllib.request, "urlopen", lambda *args, **kwargs: _HealthyAPI())

    report = module.collect(Path("wortling"), skew=lambda: 47)

    assert report["metrics"]["clock_skew_seconds"] == 47
    assert "host_clock_skew" in report["issues"]
    assert module.collect(Path("wortling"), skew=lambda: 0.2)["issues"] == []


class _Answer:
    """What subprocess.run returns, for a fake that answers docker."""

    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


class _HealthyAPI:
    """A health endpoint that says ok, as a context manager like urlopen's."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return b'{"status": "ok"}'


_REAL_RUN = subprocess.run

_CURRENT = {
    "distance": None,
    "head": None,
    "head_commit_age_seconds": None,
    "issue": None,
    "reason": None,
}


class _Docker:
    """subprocess.run for a docker daemon that has (or has not) a worker.

    Records every argv so a test can assert what the watchdog actually invoked,
    which is the whole point of the compose finding: the command it ran was the
    defect, not the answer it got.
    """

    def __init__(self, names=("wortling-worker-1",), stdout="", stderr="", returncode=0):
        self.names, self.stdout, self.stderr, self.returncode = names, stdout, stderr, returncode
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[:1] == ["git"]:
            # The deployment check asks the checkout which commit it is. That is
            # a fact about this repository, not about the daemon, so it goes to
            # git: the fake exists to catch a probe that shells out where the
            # API was meant to be used, not to stand in for the whole machine.
            return _REAL_RUN(argv, **kwargs)
        if argv[:2] == ["docker", "ps"]:
            return _Answer(stdout="".join(name + "\n" for name in self.names))
        if argv[:2] == ["docker", "exec"]:
            return _Answer(self.stdout, self.stderr, self.returncode)
        raise AssertionError(f"the watchdog ran something unexpected: {argv}")


def _watching(monkeypatch, docker):
    module = monitor_module()
    monkeypatch.setattr(module.subprocess, "run", docker)
    monkeypatch.setattr(module.urllib.request, "urlopen", lambda *args, **kwargs: _HealthyAPI())
    # The deployment check asks the repository under the watchdog which commit
    # it is; that is a fact about this checkout, not about the probe, so it is
    # answered here and asserted in test_monitor_deployment.py instead. The
    # fetch that keeps origin/main fresh is stubbed for the same reason: no
    # test run should reach a remote.
    monkeypatch.setattr(module, "deployment_state", lambda *args, **kwargs: _CURRENT)
    monkeypatch.setattr(module, "refresh_origin", lambda *args, **kwargs: True)
    return module


def test_host_watchdog_detects_api_and_worker_outages(monkeypatch):
    module = monitor_module()

    def broken(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(module.urllib.request, "urlopen", broken)
    monkeypatch.setattr(module.subprocess, "run", broken)
    report = module.collect(".")
    assert report["issues"] == ["api_unreachable", "probe_cannot_run"]
    assert "probe_error" in report["metrics"]


def test_the_probe_does_not_go_through_compose(monkeypatch):
    """The outage: compose refuses to interpolate without BUILD_SHA, so a
    watchdog that exec'd through it went blind in a checkout on main while the
    worker answered fine. The probe now asks the daemon for the container, which
    needs no compose file and no build sha."""
    monkeypatch.delenv("BUILD_SHA", raising=False)
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    repo = Path("wortling")
    docker = _Docker(stdout=json.dumps({"issues": [], "metrics": {"jobs": {"done": 49}}}))
    module = _watching(monkeypatch, docker)

    report = module.collect(repo)

    assert report == {"issues": [], "metrics": {"jobs": {"done": 49}}}
    compose_calls = [
        call
        for call in docker.calls
        if call[0] == "docker-compose" or call[:2] == ["docker", "compose"]
    ]
    assert not compose_calls, compose_calls
    assert [
        "docker",
        "exec",
        "wortling-worker-1",
        "wortling",
        "ops-check",
        "--probe-provider",
    ] in docker.calls
    ps = next(call for call in docker.calls if call[:2] == ["docker", "ps"])
    assert f"label=com.docker.compose.project={Path(repo).resolve().name.lower()}" in ps, ps


def test_a_probe_that_cannot_run_names_the_toolchain_not_the_worker(monkeypatch):
    """Fourteen hours of "worker_probe_unavailable" with the worker healthy.
    A probe that never ran is a fact about the watchdog, and it has to carry the
    reason it could not run."""
    docker = _Docker(names=(), stdout="", stderr="")
    module = _watching(monkeypatch, docker)

    report = module.collect(".")

    assert report["issues"] == ["probe_cannot_run"]
    assert "no running worker container" in report["metrics"]["probe_error"]


def test_the_reason_the_probe_could_not_run_survives_into_the_report(monkeypatch):
    gate = "error while interpolating services.api.build.args.BUILD_SHA: required variable"
    docker = _Docker(stdout="", stderr=gate, returncode=1)
    module = _watching(monkeypatch, docker)

    report = module.collect(".")

    assert report["issues"] == ["probe_cannot_run"]
    assert "BUILD_SHA" in report["metrics"]["probe_error"]


def test_a_worker_that_reports_issues_is_still_the_workers_problem(monkeypatch):
    stdout = json.dumps({"issues": ["failed_jobs"], "metrics": {"jobs": {"failed": 1}}})
    docker = _Docker(stdout=stdout)
    module = _watching(monkeypatch, docker)

    report = module.collect(".")

    assert report["issues"] == ["failed_jobs"]
    assert report["metrics"] == {"jobs": {"failed": 1}}


def test_the_watchdog_names_a_deployment_that_is_behind(monkeypatch):
    """The finding this check exists for: a worker whose alert-clearing fix was
    merged and never deployed answered "up" to every probe that did not ask what
    commit it was."""
    module = _watching(monkeypatch, _Docker(stdout=json.dumps({"issues": [], "metrics": {}})))
    monkeypatch.setattr(
        module,
        "deployment_state",
        lambda *args, **kwargs: {
            "distance": 7,
            "head": "c3f4db8",
            "head_commit_age_seconds": 3 * 86400,
            "issue": "stale_deployment",
            "reason": None,
        },
    )
    report = module.collect(".")
    assert "stale_deployment" in report["issues"]
    assert report["metrics"]["deployment_distance"] == 7
    assert report["metrics"]["checkout_head"] == "c3f4db8"


def test_the_watchdog_names_a_checkout_that_is_behind_origin_main(monkeypatch):
    """A current image measured from an old checkout is still a blind watchdog:
    on 2026-12-19 the checkout sat twenty commits behind origin/main and read
    deployment_distance 0 while main's fix was not deployed."""
    module = _watching(monkeypatch, _Docker(stdout=json.dumps({"issues": [], "metrics": {}})))
    monkeypatch.setattr(
        module,
        "deployment_state",
        lambda *args, **kwargs: {
            "distance": 0,
            "checkout_behind": 1,
            "checkout_issue": "watchdog_checkout_behind",
            "head": "01da9e0",
            "target": "3169364",
            "head_commit_age_seconds": 2 * 86400,
            "issue": None,
            "reason": None,
        },
    )
    report = module.collect(".")
    assert "watchdog_checkout_behind" in report["issues"]
    assert report["metrics"]["checkout_behind"] == 1
    assert report["metrics"]["deployment_target"] == "3169364"
    assert report["metrics"]["deployment_distance"] == 0


def install_monitor_module():
    path = Path(__file__).resolve().parents[1] / "deploy" / "install-monitor.py"
    spec = importlib.util.spec_from_file_location("wortling_install_monitor", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_installed_plist_carries_no_build_sha(tmp_path):
    """A commit id parked in a launchd plist is how the watchdog was unblinded
    on 2026-11-01, and how it would have been blinded again by the next
    install. The probe needs no build sha; the plist must not imply one."""
    import plistlib
    import re

    repo = tmp_path / "wortling"
    logs = tmp_path / "logs"
    payload = install_monitor_module().plist(repo, tmp_path, logs)

    assert "BUILD_SHA" not in payload.decode()
    assert not re.search(r"\b[0-9a-f]{40}\b", payload.decode())
    assert plistlib.loads(payload)["Label"] == "space.sublayer.wortling-monitor"


def test_the_probe_refuses_to_choose_between_two_worker_containers(monkeypatch):
    """Two workers for one project is not a question with an answer. Picking the
    first name docker prints is how a check on the wrong container passes."""
    repo = Path("wortling")
    docker = _Docker(names=("wortling-worker-1", "wortling-worker-2"), stdout="{}")
    module = _watching(monkeypatch, docker)

    report = module.collect(repo)

    assert report["issues"] == ["probe_cannot_run"]
    assert "several worker containers" in report["metrics"]["probe_error"]
    assert not [call for call in docker.calls if call[:2] == ["docker", "exec"]]


def _stale_worker():
    return json.dumps(
        {"issues": ["worker_heartbeat_stale"], "metrics": {"worker_heartbeat_age_seconds": 905}}
    )


def test_a_stale_heartbeat_across_a_gap_in_the_watchdogs_runs_is_not_an_issue(monkeypatch):
    """The 2026-11-28T00:47 reading: 905 seconds, after the host slept through it.

    Both the worker and the watchdog live on this host, so a suspend freezes them
    together and the first look after waking finds a heartbeat as old as the
    sleep. The reading is kept as a metric and the gap is named, but the run does
    not file a queue entry for a worker that is beating by the time anybody reads
    it.
    """
    module = _watching(monkeypatch, _Docker(stdout=_stale_worker()))
    report = module.collect(".", since=1000.0, clock=lambda: 1000.0 + 5400)
    assert report["issues"] == []
    assert report["metrics"]["watchdog_gap_seconds"] == 5400
    assert report["metrics"]["heartbeat_stale_after_gap"] is True
    assert report["metrics"]["worker_heartbeat_age_seconds"] == 905


def test_a_stale_heartbeat_without_a_gap_is_still_named(monkeypatch):
    """The excuse is the gap, not the issue: a watchdog that ran on time and
    found a stale heartbeat is looking at a worker that stopped."""
    module = _watching(monkeypatch, _Docker(stdout=_stale_worker()))
    report = module.collect(".", since=1000.0, clock=lambda: 1000.0 + 300)
    assert report["issues"] == ["worker_heartbeat_stale"]
    assert "watchdog_gap_seconds" not in report["metrics"]


def test_the_watchdog_reads_its_own_last_run_without_guessing(tmp_path):
    module = monitor_module()
    assert module.last_snapshot(tmp_path / "absent.json") is None
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"checked_at": 1795813953.4, "issues": []}))
    assert module.last_snapshot(state) == 1795813953.4
    state.write_text("{not json")
    assert module.last_snapshot(state) is None
    state.write_text(json.dumps({"issues": []}))
    assert module.last_snapshot(state) is None
