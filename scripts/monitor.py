#!/usr/bin/env python3
"""Independent host watchdog: API, worker, queue, scheduler, backups, provider.

Run every five minutes using deploy/install-monitor.py. Only aggregate signals
leave the host. What it finds goes to the crew's Switchboard queue, where the
people who can fix it read it; the Telegram credentials stay only as the fallback
page for a queue that cannot be written. That is the harness's arrangement since
2026-10-21, and the opposite of paging the operator for two days over one
rejected AnkiWeb request.
"""

import argparse
import email.utils
import hashlib
import json
import os
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

# Seconds of clock error worth naming as an issue in its own right. AnkiWeb
# refuses a sync long before this; the point of the number is that a crew member
# reads "0.2s" and knows the vendor's sentence was not the diagnosis.
CLOCK_SKEW_LIMIT = 30

# How long a merge may sit undeployed before the watchdog names it. Building is a
# deliberate act here (`scripts/build.sh`), so a commit that reached main an hour
# ago is not a finding. One that has been ready for a day and is still not what
# serves requests is the defect nobody can see from outside: the alert-clearing
# fix in eb49131 merged on 2026-11-07 into a service whose image was built on
# 2026-11-02, so four application alerts could not be cleared by the code that
# was supposed to clear them, and every check on the host said the worker was up.
DEPLOYMENT_GRACE_SECONDS = 24 * 3600

# How long the watchdog may go between its own runs before a gap is read as
# "this host was not running it" rather than as lateness. Twice the monitor's
# 300-second StartInterval: one missed tick is lateness, two is a suspended
# machine or a dead job. On 2026-11-28T00:47+01:00 a wake from ninety minutes of
# sleep produced `worker_heartbeat_stale` at 905 seconds with the worker five
# seconds old by the time anyone looked: both processes were frozen together,
# and none of the fifteen-minute silence was about the worker.
SUSPEND_SLACK_SECONDS = 600

# Where the watchdog records its own last run and what it delivered. The same
# file `deploy/install-monitor.py` installs and `notify` updates.
DEFAULT_STATE = "~/.local/state/wortling-monitor/state.json"

# The closed set of issue names this watchdog may raise and the component each
# one speaks about. It is data in the repo rather than a constant here, because
# the names come from two places - this script and the worker's own ops-check -
# and the whole point is that a reader can tell which component a name is about.
# On 2026-11-01 a probe reported its own failure under the worker's name across
# 173 records and paged for fourteen hours; a name that does not say which thing
# is broken is the defect, not the wording of the alert.
ISSUE_REGISTRY = Path(__file__).resolve().parents[1] / "config" / "watchdog-issues.json"


def declared_issues(path=ISSUE_REGISTRY):
    """name -> {component, meaning}, read from the registry beside the monitor."""
    with open(path) as handle:
        return json.load(handle)["issues"]


class ProbeCannotRun(RuntimeError):
    """The probe never got as far as asking the worker anything.

    This is not a statement about the worker. Reporting it as one is what paged
    the operator for fourteen hours with "worker_probe_unavailable" while the
    worker answered `ops-check` fine on every hand-run, and the reason - compose
    refusing to interpolate a missing BUILD_SHA - sat on a stderr nobody kept.

    One worker fault lands here too, deliberately: a worker whose `ops-check`
    exits without a parsable report. The text of that crash rides in
    `metrics["probe_error"]`, and the issue is still named for the probe because
    that is what an operator has to look at first.
    """


def compose_project(repo):
    """The compose project a checkout belongs to, as compose itself derives it.

    `COMPOSE_PROJECT_NAME` wins; otherwise compose uses the directory name,
    lowercased with anything outside `[a-z0-9_-]` dropped. Scoping the docker
    query to this project is what stops a second learner's worker from answering
    for this one.
    """
    name = os.environ.get("COMPOSE_PROJECT_NAME") or Path(repo or ".").resolve().name
    return "".join(
        character for character in name.lower() if character.isalnum() or character in "-_"
    )


def worker_container(repo, timeout=30):
    """The running worker container for this checkout, addressed without compose.

    `docker-compose exec` interpolates the whole compose file before it does
    anything, and compose.yaml requires BUILD_SHA (the build gate), so a
    watchdog that shells out through compose goes blind in a checkout that is on
    main - a requirement that has nothing to do with exec'ing into a container
    that is already running. Asking the docker daemon for the container skips
    the file entirely.

    The question is scoped to the checkout's compose project and refused when it
    has more than one answer: another project's idle worker reporting zero
    running jobs is indistinguishable from this one's, and picking the first
    name docker prints is how a check on the wrong container passes.
    """
    project = compose_project(repo)
    try:
        result = subprocess.run(
            [
                "docker",
                "ps",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--filter",
                "label=com.docker.compose.service=worker",
                "--format",
                "{{.Names}}",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProbeCannotRun(f"docker ps could not run: {exc}") from None
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode or not names:
        raise ProbeCannotRun(
            f"no running worker container for project {project}: "
            + (result.stderr.strip() or "docker ps returned nothing")
        )
    if len(names) > 1:
        raise ProbeCannotRun(
            f"project {project} has several worker containers and none can be assumed: "
            + ", ".join(sorted(names))
        )
    return names[0]


def probe_worker(repo, timeout=60):
    """The worker's own operational report, or ProbeCannotRun."""
    container = worker_container(repo)
    try:
        result = subprocess.run(
            ["docker", "exec", container, "wortling", "ops-check", "--probe-provider"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProbeCannotRun(f"docker exec into {container} could not run: {exc}") from None
    try:
        report = json.loads(result.stdout)
    except ValueError as exc:
        raise ProbeCannotRun(
            "the probe produced no report from "
            + container
            + ": "
            + (result.stderr.strip() or str(exc))
        ) from None
    return report, result.returncode, result.stderr.strip()


def refresh_origin(repo, timeout=30):
    """Fetch origin so the deployment check reads main as it is now.

    The checkout's `origin/main` is only as current as the last fetch. Without
    this, a watchdog running from an old checkout would compare against an old
    idea of main and go quiet while main moved on. A failed fetch is not itself
    reported: the last known main is still the best reference available, and
    the next run will try again.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(Path(repo or ".")), "fetch", "--quiet", "origin"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def deployment_state(repo, build_sha, *, now=None, grace=DEPLOYMENT_GRACE_SECONDS):
    """What is serving, measured against what main says should be running.

    Returns `distance` (commits main has that the running image does not),
    `checkout_behind` (commits origin/main has that the watchdog's checkout does
    not), `head`, `target`, `head_commit_age_seconds`, a `reason` when the
    answer is unknown, and the issue to name, if any.

    The comparison target is `origin/main`, falling back to `HEAD` only when a
    checkout has no origin/main (as in unit fixtures). Comparing against the
    checkout's own HEAD is the defect this closes: on 2026-12-19 the checkout
    sat at 01da9e0 while origin/main carried #35 (3169364), so the running
    containers were measured against the stale HEAD and `deployment_distance`
    read 0 while main's fix was not deployed. When HEAD is behind origin/main,
    `checkout_issue` names `watchdog_checkout_behind`.

    An unknown is returned as unknown. Answering "up to date" for an image
    built before `scripts/build.sh` labelled images is how a service three weeks
    behind main reads healthy: on 2026-11-22 the worker reported no BUILD_SHA at
    all and nothing noticed.
    """
    clock = now or time.time()
    repo = Path(repo or ".")

    def git(*args):
        try:
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    state = {
        "distance": None,
        "checkout_behind": None,
        "checkout_issue": None,
        "head": None,
        "target": None,
        "head_commit_age_seconds": None,
        "issue": None,
        "reason": None,
    }
    head = git("rev-parse", "HEAD")
    if head is None or head.returncode or not head.stdout.strip():
        state["reason"] = (
            "the checkout is not a git repository, so there is nothing to compare with"
        )
        return state
    state["head"] = head.stdout.strip()[:12]
    origin_main = git("rev-parse", "--verify", "--quiet", "origin/main")
    if origin_main is not None and origin_main.returncode == 0 and origin_main.stdout.strip():
        target_ref = "origin/main"
        target_sha = origin_main.stdout.strip()
    else:
        target_ref = "HEAD"
        target_sha = head.stdout.strip()
    state["target"] = target_sha[:12]
    if target_ref != "HEAD":
        behind = git("rev-list", "--count", f"HEAD..{target_ref}")
        if behind is not None and behind.returncode == 0 and behind.stdout.strip():
            state["checkout_behind"] = int(behind.stdout.strip())
            if state["checkout_behind"]:
                state["checkout_issue"] = "watchdog_checkout_behind"
    committed = git("log", "-1", "--format=%ct", target_ref)
    if committed is not None and committed.returncode == 0 and committed.stdout.strip():
        state["head_commit_age_seconds"] = round(clock - int(committed.stdout.strip()))

    # A clock that reads the target's own age as negative is a host problem
    # this function cannot fix; treat it as old enough to name rather than
    # letting the comparison go quiet.
    ready = state["head_commit_age_seconds"] is None or state["head_commit_age_seconds"] >= grace

    def unknown(reason):
        state["reason"] = reason
        if ready:
            state["issue"] = "deployment_unverifiable"
        return state

    if not build_sha:
        return unknown(
            "the worker reports no build label (WORTLING_BUILD_SHA), so it cannot say "
            "what it is running"
        )
    # `git()` answers None when the call could not run at all, which includes the
    # 30-second timeout: a slow cat-file must read as unknown, not take the
    # watchdog down with an AttributeError on the way to saying so.
    probed = git("cat-file", "-e", build_sha + "^{commit}")
    if probed is None or probed.returncode:
        return unknown(f"the worker reports {build_sha[:12]}, which this checkout does not have")

    compared = git("rev-list", "--left-right", "--count", f"{build_sha}...{target_ref}")
    if compared is None or compared.returncode:
        return unknown("git could not compare the running commit with main")
    running_only, target_only = (int(part) for part in compared.stdout.split())
    if running_only:
        against = "this checkout" if target_ref == "HEAD" else target_ref
        return unknown(f"the worker runs {running_only} commit(s) that are not in {against}")
    state["distance"] = target_only
    if target_only and ready:
        state["issue"] = "stale_deployment"
    return state


def collect(repo=None, *, skew=None, since=None, clock=time.time):
    issues = []
    metrics = {}
    measured = (skew or clock_skew)()
    if measured is not None:
        metrics["clock_skew_seconds"] = measured
        if abs(measured) > CLOCK_SKEW_LIMIT:
            issues.append("host_clock_skew")
    try:
        with urllib.request.urlopen("http://127.0.0.1:8787/v1/health", timeout=5) as response:
            if json.load(response).get("status") != "ok":
                issues.append("api_unhealthy")
    except Exception:
        issues.append("api_unreachable")
    try:
        report, returncode, stderr = probe_worker(repo)
    except ProbeCannotRun as exc:
        # Distinct from a sick worker, and carrying the reason: a check that
        # could not run is a fact about the watchdog, never about the service.
        issues.append("probe_cannot_run")
        metrics = {**metrics, "probe_error": str(exc)[:400]}
        return {"issues": sorted(set(issues)), "metrics": metrics}
    issues.extend(report["issues"])
    metrics = {**metrics, **report["metrics"]}
    refresh_origin(repo)
    deployment = deployment_state(repo, report["metrics"].get("build_sha"))
    if deployment["head"]:
        metrics["checkout_head"] = deployment["head"]
    if deployment.get("target"):
        metrics["deployment_target"] = deployment["target"]
    if deployment["head_commit_age_seconds"] is not None:
        metrics["checkout_head_age_seconds"] = deployment["head_commit_age_seconds"]
    if deployment["distance"] is not None:
        metrics["deployment_distance"] = deployment["distance"]
    if deployment.get("checkout_behind") is not None:
        metrics["checkout_behind"] = deployment["checkout_behind"]
    # A reason with no head means the watchdog is not running from the
    # checkout at all; there is nothing to measure and nothing to report.
    if deployment["reason"] and deployment["head"]:
        metrics["deployment_note"] = deployment["reason"]
    # The names are spelled out rather than appended from the dict: this file's
    # issue names are a closed set the registry checks by reading
    # `issues.append("...")` out of the syntax tree, and a name arriving through
    # a variable is a name nobody can audit.
    if deployment.get("checkout_issue") == "watchdog_checkout_behind":
        issues.append("watchdog_checkout_behind")
    if deployment["issue"] == "stale_deployment":
        issues.append("stale_deployment")
    elif deployment["issue"] == "deployment_unverifiable":
        issues.append("deployment_unverifiable")
    if returncode and not report["issues"]:
        issues.append("worker_probe_failed")
        if stderr:
            metrics = {**metrics, "probe_warning": stderr[:400]}
    # A heartbeat that went stale across a gap in the watchdog's own runs is not
    # evidence about the worker. Both processes live on this host, so a suspend
    # freezes them together: the worker does not beat while the machine is
    # asleep, and the watchdog's first look after waking finds a heartbeat as old
    # as the sleep. Saying "the worker stopped" from that reading is how a
    # healthy service earns a queue entry every time the laptop lid closes. The
    # gap is recorded instead, and the next run - which has no gap and sees a
    # worker that is beating again - judges it properly.
    if since is not None:
        gap = clock() - since
        if gap > SUSPEND_SLACK_SECONDS:
            metrics["watchdog_gap_seconds"] = round(gap)
            if "worker_heartbeat_stale" in issues:
                issues = [issue for issue in issues if issue != "worker_heartbeat_stale"]
                metrics["heartbeat_stale_after_gap"] = True
    return {"issues": sorted(set(issues)), "metrics": metrics}


def send_alert(message):
    directory = Path.home() / ".config/iris-telegram"
    token = (directory / "token").read_text().strip()
    chat = (directory / "chat_id").read_text().strip()
    data = urllib.parse.urlencode({"chat_id": chat, "text": message}).encode()
    request = urllib.request.Request(
        "https://api.telegram.org/bot" + token + "/sendMessage", data=data
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        if not json.load(response).get("ok"):
            raise RuntimeError("Telegram did not accept the alert")


def file_todo(title, payload, key, *, runner=subprocess.run):
    """Hand this to the crew as a Switchboard todo; raise if the queue cannot be written.

    The crew reads a queue; the operator reads a phone. Filing first is the same
    decision the harness made for its notify hook on 2026-10-21 - a queue item
    and a quiet phone, with the page kept only as the fallback for a queue that
    cannot be written. Two days of paging over one rejected AnkiWeb request is
    what the other order costs.

    `sbpush` is the station's one-line queue write, and deploy/install-monitor.py
    puts it on this job's PATH. The key is stable for one reported incident, so a
    repeated five-minute run does not mint a second todo.
    """
    result = runner(
        ["sbpush", "-key", key, "-title", title, "-payload", json.dumps(payload, sort_keys=True)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError((result.stderr or "sbpush failed").strip()[:400])
    return result.stdout


def describe(issues, path=ISSUE_REGISTRY):
    """(components, undeclared) for a set of issue names, never raising.

    A watchdog that cannot read its own registry still has to file the fault it
    found: losing a real signal because the label lookup failed would be worse
    than the missing label. So an unreadable registry yields an empty map and
    every name counts as undeclared, which is exactly what is true.
    """
    try:
        known = declared_issues(path)
    except (OSError, ValueError, KeyError):
        return {}, sorted(set(issues))
    components = {name: known[name]["component"] for name in issues if name in known}
    return components, sorted(name for name in set(issues) if name not in known)


def incident_key(issues, moment):
    """One key per incident per day, so the queue hears about it once a day."""
    day = time.strftime("%Y%m%d", time.gmtime(moment))
    digest = hashlib.sha1("|".join(issues).encode()).hexdigest()[:12]
    return f"wortling-monitor-{day}-{digest}"


def incident_payload(issues, metrics, components=None, undeclared=None):
    """What a crew member needs to start, as a work order rather than an alert.

    `components` is the registry's answer to "which thing is this about", so a
    reader is not left to infer it from the name. `undeclared` names any issue
    the registry does not hold: that is a defect in the emitter rather than in
    the service, and the todo says so instead of the reader guessing.
    """
    return {
        "name": "wortling-monitor",
        "scheduled": True,
        "issues": issues,
        "components": components or {},
        "undeclared_issues": undeclared or [],
        "metrics": metrics,
        "instructions": (
            "The wortling watchdog reported this. Read "
            "~/Library/Logs/wortling/monitor.log for the recent snapshots and "
            "~/.local/state/wortling-monitor/state.json for what was delivered, "
            "then re-run the probe where the watchdog runs it, inside the worker "
            "container: `docker exec <container> wortling ops-check "
            "--probe-provider`. Run from a checkout instead and it reports a "
            "missing database and a missing worker heartbeat that describe the "
            "checkout, not the deployment. An alert that its own "
            "success did not clear, or that outlived its horizon, is a defect "
            "worth a case: the alert kinds, their clearing paths and their "
            "horizons live in src/wortling/alerts.py. The operator is "
            "deliberately not paged for work the crew can do."
        ),
    }


def clock_skew(timeout=5):
    """This host's clock against a remote authority, in seconds, or None.

    AnkiWeb refuses a sync whose client clock is too far off, and its sentence
    about it reaches a reader as the whole story: "your clock is not set to the
    correct time". The number is what a crew member needs in order to decide
    whether to touch time at all, so measure it rather than relaying the words.
    """
    request = urllib.request.Request(
        "https://www.cloudflare.com", method="HEAD", headers={"User-Agent": "wortling-monitor"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            header = response.headers.get("Date")
    except Exception:
        return None
    if not header:
        return None
    try:
        authority = email.utils.parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return None
    return round(authority.timestamp() - time.time())


def notify(report, state_path, *, filer=None, sender=send_alert, clock=time.time):
    """Record the report where the crew reads it, and page only if that fails."""
    filer = filer or file_todo
    try:
        previous = json.loads(state_path.read_text())
    except (FileNotFoundError, ValueError):
        previous = {}
    issues = report["issues"]
    changed = issues != previous.get("issues", [])
    # A queue item is not a page: it waits until somebody works it, so a
    # repeating problem needs a fresh entry only once a day, not every hour.
    due = clock() - previous.get("last_filed", 0) >= 24 * 3600
    # A recovery is history, not work. Filing "operational checks are healthy"
    # handed the crew a queue entry with nothing in it to triage, and the state
    # file written below already records the moment the issue list emptied.
    if issues and (changed or due):
        title = "wortling needs attention: " + ", ".join(issues)
        key = incident_key(issues, clock())
        if previous.get("filed_key") == key:
            # This incident is already on the crew's queue today. Filing it
            # again is a treadmill, and paging is the thing being fixed.
            pass
        else:
            try:
                filer(
                    title,
                    incident_payload(
                        issues,
                        report.get("metrics", {}),
                        *describe(issues),
                    ),
                    key,
                )
            except Exception:
                # The queue is the crew's path to this. When it cannot be
                # written the operator is the only reader left, so the page
                # survives here and nowhere else.
                sender(title)
            previous["filed_key"] = key
            previous["last_filed"] = clock()
    previous.update(report, checked_at=clock())
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = state_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(previous))
    temporary.chmod(0o600)
    temporary.replace(state_path)


def last_snapshot(state_path=None):
    """When this watchdog last recorded a run, or None if it never has.

    It is the watchdog's own record of having looked, and it is the only way the
    next run can tell "nothing has happened for ninety minutes" from "this
    machine was not here to look". A missing or unreadable state file answers
    None: an unknown gap must never be read as a known one.
    """
    path = Path(state_path or DEFAULT_STATE).expanduser()
    try:
        value = json.loads(path.read_text()).get("checked_at")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, (int, float)) else None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    state_path = Path(DEFAULT_STATE).expanduser()
    report = collect(Path(__file__).resolve().parents[1], since=last_snapshot(state_path))
    print(json.dumps({"checked_at": time.time(), **report}), flush=True)
    if not args.dry_run:
        try:
            notify(report, state_path)
        except Exception:
            # urllib exceptions can embed the Telegram URL, which contains a secret.
            print("Wortling monitor alert delivery/state update failed", flush=True)
            raise SystemExit(2) from None
    raise SystemExit(1 if report["issues"] else 0)


if __name__ == "__main__":
    os.umask(0o077)
    main()
