"""The watchdog can say whether the service is running the code main calls for.

WHY THIS FILE EXISTS
--------------------
On 2026-11-22 the worker reported `application_alerts_unacknowledged` for four
alerts it could not clear, because the code that clears them (`eb49131`, merged
2026-11-07) was never deployed: the image serving requests was built
2026-11-02, and the container answered with no `BUILD_SHA` at all. Every check on
the host said the worker was up, its heartbeat was five seconds old, and the
provider answered 200. Nothing on the station was in a position to notice that
the running service was three weeks behind the repository, because nothing
asked it what it was.

So `deployment_state` compares the build the worker reports with the checkout
the monitor already runs from, and the two silences matter as much as the
finding:

- a commit merged an hour ago is not a defect, because building is a deliberate
  act (`scripts/build.sh`) and a watchdog that rings for it would be ringing
  every merge day;
- an image that cannot name itself is not "up to date". It is unknown, and after
  a day it is named, because that is exactly the state that hid this bug.
"""

import importlib.util
import os
import subprocess
import time
from pathlib import Path

import pytest

GIT_ENV = {
    "GIT_AUTHOR_NAME": "watchdog",
    "GIT_AUTHOR_EMAIL": "watchdog@example.invalid",
    "GIT_COMMITTER_NAME": "watchdog",
    "GIT_COMMITTER_EMAIL": "watchdog@example.invalid",
}

DAY = 24 * 3600


def monitor():
    path = Path(__file__).resolve().parents[1] / "scripts" / "monitor.py"
    spec = importlib.util.spec_from_file_location("wortling_monitor_deployment", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(cwd, *args):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A checkout on main with three commits, oldest first."""
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "--initial-branch=main", "--quiet")
    shas = []
    for index in range(3):
        (root / "file.txt").write_text(f"{index}\n")
        git(root, "add", "file.txt")
        git(root, "commit", "--quiet", "-m", f"commit {index}")
        shas.append(git(root, "rev-parse", "HEAD"))
    return root, shas


def aged(repo, seconds):
    """The time the fixture's newest commit was made, plus `seconds`."""
    committed = int(git(repo, "log", "-1", "--format=%ct", "HEAD"))
    return committed + seconds


def test_running_the_checkout_head_is_not_an_issue(repo):
    root, shas = repo
    state = monitor().deployment_state(root, shas[-1], now=aged(root, 5 * DAY))
    assert state["distance"] == 0
    assert state["issue"] is None
    assert state["reason"] is None


def test_a_behind_image_is_named_once_the_commit_is_a_day_old(repo):
    root, shas = repo
    state = monitor().deployment_state(root, shas[0], now=aged(root, DAY + 60))
    assert state["distance"] == 2
    assert state["issue"] == "stale_deployment"


def test_a_merge_that_is_hours_old_is_not_a_finding(repo):
    root, shas = repo
    state = monitor().deployment_state(root, shas[0], now=aged(root, 3600))
    assert state["distance"] == 2, "the distance is still measured"
    assert state["issue"] is None, "a merge is allowed to sit undeployed for a day"


def test_an_image_that_cannot_name_itself_is_unknown_not_current(repo):
    root, _ = repo
    state = monitor().deployment_state(root, None, now=aged(root, 5 * DAY))
    assert state["distance"] is None
    assert state["issue"] == "deployment_unverifiable"
    assert "WORTLING_BUILD_SHA" in state["reason"]


def test_a_new_checkout_with_no_build_sha_is_quiet_for_a_day(repo):
    root, _ = repo
    state = monitor().deployment_state(root, "", now=aged(root, 600))
    assert state["issue"] is None
    assert state["distance"] is None


def test_a_sha_this_checkout_has_never_seen_is_unknown(repo):
    root, _ = repo
    state = monitor().deployment_state(root, "0" * 40, now=aged(root, 5 * DAY))
    assert state["issue"] == "deployment_unverifiable"
    assert "does not have" in state["reason"]


def test_running_code_that_is_not_in_the_checkout_is_unknown(repo):
    """A commit this checkout has, but that main never carried.

    An image built from an unmerged branch is still a real image and still
    reports a readable sha; the distance to main says nothing about it, so it is
    unknown rather than "0 commits behind".
    """
    root, _ = repo
    git(root, "checkout", "-q", "-b", "side")
    (root / "side.txt").write_text("side\n")
    git(root, "add", "side.txt")
    git(root, "commit", "--quiet", "-m", "never merged")
    sha = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")
    state = monitor().deployment_state(root, sha, now=aged(root, 5 * DAY))
    assert state["issue"] == "deployment_unverifiable"
    assert "not in this checkout" in state["reason"]


def test_a_directory_that_is_not_a_repository_does_not_crash_the_watchdog(tmp_path):
    state = monitor().deployment_state(tmp_path, "0" * 40, now=time.time())
    assert state["issue"] is None
    assert state["distance"] is None
    assert "not a git repository" in state["reason"]


def test_a_git_call_that_cannot_run_is_unknown_not_a_traceback(repo, monkeypatch):
    """A slow `git cat-file` must read as unknown, not take the run down.

    `git()` answers None when the call could not run at all, which includes the
    30-second timeout, and the first draft read `.returncode` off that None: one
    slow call replaced the watchdog's report with an AttributeError, which is
    the silence this check exists to end.
    """
    root, _ = repo
    module = monitor()
    real = module.subprocess.run

    def slow_for_cat_file(argv, **kwargs):
        if argv[:4] == ["git", "-C", str(root), "cat-file"]:
            raise subprocess.TimeoutExpired(argv, 30)
        return real(argv, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", slow_for_cat_file)
    state = module.deployment_state(root, "0" * 40, now=aged(root, 5 * DAY))
    assert state["issue"] == "deployment_unverifiable"
    assert "does not have" in state["reason"]


def repo_with_upstream(tmp_path):
    """A checkout on main whose origin/main has merged one commit it never pulled.

    Returns (checkout, checked_out_commits, merged_commit). The merge happened
    in another clone and was pushed to the bare remote; `checkout` has fetched
    it so `origin/main` points at the merge while its own HEAD does not.
    """
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "--quiet", str(remote), str(checkout))
    shas = []
    for index in range(3):
        (checkout / "file.txt").write_text(f"{index}\n")
        git(checkout, "add", "file.txt")
        git(checkout, "commit", "--quiet", "-m", f"commit {index}")
        shas.append(git(checkout, "rev-parse", "HEAD"))
    git(checkout, "push", "--quiet", "-u", "origin", "main")
    merged = tmp_path / "merged"
    git(tmp_path, "clone", "--quiet", str(remote), str(merged))
    (merged / "file.txt").write_text("merged\n")
    git(merged, "add", "file.txt")
    git(merged, "commit", "--quiet", "-m", "merged")
    merge_sha = git(merged, "rev-parse", "HEAD")
    git(merged, "push", "--quiet", "origin", "main")
    git(checkout, "fetch", "--quiet", "origin")
    return checkout, shas, merge_sha


def test_a_checkout_behind_origin_main_is_named(tmp_path):
    """2026-12-19: the watchdog's checkout sat at 01da9e0 while origin/main
    carried #35. A monitor whose HEAD is one merge behind must say so by name,
    even when the running image is current, because every measurement it makes
    is against stale code."""
    root, _, merge_sha = repo_with_upstream(tmp_path)
    state = monitor().deployment_state(root, merge_sha, now=aged(root, 2 * DAY))
    assert state["target"] == merge_sha[:12]
    assert state["checkout_behind"] == 1
    assert state["checkout_issue"] == "watchdog_checkout_behind"
    assert state["distance"] == 0, "the running image is origin/main's head"
    assert state["issue"] is None


def test_pulling_the_checkout_goes_quiet(tmp_path):
    root, _, merge_sha = repo_with_upstream(tmp_path)
    git(root, "pull", "--quiet", "--ff-only")
    state = monitor().deployment_state(root, merge_sha, now=aged(root, 2 * DAY))
    assert state["checkout_behind"] == 0
    assert state["checkout_issue"] is None
    assert state["distance"] == 0
    assert state["issue"] is None


def test_running_code_is_measured_against_origin_main_not_the_stale_checkout(tmp_path):
    """The bug in full: checkout HEAD and the running image were the same old
    commit, so comparing against HEAD reported distance 0 while main's merged
    fix was not deployed. Against origin/main the distance is one."""
    root, shas, _ = repo_with_upstream(tmp_path)
    state = monitor().deployment_state(root, shas[-1], now=aged(root, 2 * DAY))
    assert state["distance"] == 1
    assert state["issue"] == "stale_deployment"
    assert state["checkout_behind"] == 1
    assert state["checkout_issue"] == "watchdog_checkout_behind"


def test_refresh_origin_sees_a_merge_nobody_pulled(tmp_path):
    """origin/main is only as fresh as the last fetch. The watchdog fetches so
    a merge nobody pulled still shows up as a behind checkout."""
    root, shas, merge_sha = repo_with_upstream(tmp_path)
    # Put origin/main back to the checkout's head, as though the last fetch
    # predated the merge.
    git(root, "update-ref", "refs/remotes/origin/main", shas[-1])
    module = monitor()
    before = module.deployment_state(root, shas[-1], now=aged(root, 2 * DAY))
    assert before["checkout_behind"] == 0
    assert module.refresh_origin(root) is True
    after = module.deployment_state(root, merge_sha, now=aged(root, 2 * DAY))
    assert after["checkout_behind"] == 1
    assert after["checkout_issue"] == "watchdog_checkout_behind"
