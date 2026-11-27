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
