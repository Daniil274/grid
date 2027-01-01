"""Does GRID work on a machine where nothing was installed?

The claim behind the built-in executors is not "the tests pass" but "the
tracker runs on a machine where nothing was installed". This script checks
exactly that, by taking those programs away from its own process and then using
the built-in tracker end to end:

* the external programs are not reachable;
* ``core.tracker`` builds a project, creates issues, closes one, reads them back;
* the tool-facing seam (``tools.beads_tools``) answers in process, not through
  a subprocess.

Run it in CI on every operating system: ``python scripts/portability_check.py``.
Exit code 0 means the built-in path needs nothing from the host.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

#: Run as a file (``python scripts/portability_check.py``, as CI does) the script's
#: own directory is what sits on ``sys.path``, not the project's: the checks
#: import ``core`` and ``tools`` and would fail for a reason that is not the
#: machine. The project root goes first so both spellings check the same thing.
_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

#: Programs a bare machine does not have, and the tracker must not need.
EXTERNAL = ("docker", "node", "git", "ffmpeg")


def _strip_path(directory: Path) -> dict:
    """The environment with every external program hidden from PATH."""
    empty = directory / "empty-path"
    empty.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PATH"] = str(empty)
    return env


def _check_hidden(env: dict) -> list[str]:
    """Which of EXTERNAL are still reachable - expected to be none."""
    found = [name for name in EXTERNAL if shutil.which(name, path=env["PATH"])]
    return found


def _tracker_round_trip(project: Path) -> dict:
    """A whole small project through the built-in tracker, in this process."""
    from core.tracker.issues import Tracker

    tracker = Tracker(project)
    first = tracker.create("one", description="first issue", priority=2, issue_type="task")
    second = tracker.create("two", description="second issue", priority=1, issue_type="task",
                            depends_on=[first["id"]])
    ready = tracker.ready()
    # The blocked one waits: the state machine, not a subprocess, decides.
    tracker.close(first["id"], reason="done")
    ready_after = tracker.ready()
    tracker.update(second["id"], status="in_progress")
    listed = tracker.list()
    states = {item["id"]: item["status"] for item in listed}
    tracker.disconnect()
    return {
        "created": [first["id"], second["id"]],
        "ready_before": [issue["id"] for issue in ready],
        "ready_after": [issue["id"] for issue in ready_after],
        "listed": sorted(states),
        "states": states,
    }


def _tool_seam(project: Path) -> str:
    """The same work through the agent's own tool, as a running system calls it."""
    from tools import beads_tools

    created = beads_tools._run_native_command(
        ["create", "seam check", "--description", "through the tool", "--type", "task"],
        project,
        None,
        None,
    )
    if not created.get("success"):
        return f"create failed: {created.get('error') or created.get('output')}"
    listed = beads_tools._run_native_command(["list", "--json"], project, None, None)
    if not listed.get("success"):
        return f"list failed: {listed.get('error') or listed.get('output')}"
    data = listed.get("data")
    if isinstance(data, dict):
        data = data.get("issues")
    count = len(data) if isinstance(data, list) else -1
    return "" if count == 1 else f"expected 1 issue through the tool, got {count}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine-readable result")
    args = parser.parse_args(argv)

    report: dict = {"platform": sys.platform, "python": sys.version.split()[0]}
    failures: list[str] = []

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env = _strip_path(root)
        hidden = _check_hidden(env)
        report["reachable"] = hidden
        if hidden:
            failures.append(f"still on PATH: {', '.join(hidden)}")

        # Every step below runs with the stripped environment: a subprocess that
        # needed a program would fail here, not in a user's hands.
        previous = {key: os.environ.get(key) for key in ("PATH",)}
        os.environ.update(env)
        try:
            project = root / "project"
            project.mkdir()
            try:
                report["tracker"] = _tracker_round_trip(project)
            except Exception as exc:  # a failure is the answer, not a crash
                failures.append(f"native tracker: {exc}")
            try:
                # A directory of its own: the tool path is checked on an empty
                # project, so the count it reads means what it says.
                seam_project = root / "seam"
                seam_project.mkdir()
                seam = _tool_seam(seam_project)
                if seam:
                    failures.append(f"tool seam: {seam}")
            except Exception as exc:
                failures.append(f"tool seam: {exc}")
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    report["ok"] = not failures
    report["failures"] = failures
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"GRID on a bare machine ({report['platform']}, Python {report['python']})")
        print("  external programs reachable: " + (", ".join(report["reachable"]) or "none"))
        tracker = report.get("tracker")
        if tracker:
            print(f"  tracker: created {len(tracker['created'])}, "
                  f"ready before closing the blocker {len(tracker['ready_before'])}, "
                  f"after {len(tracker['ready_after'])}")
        if failures:
            for failure in failures:
                print(f"  FAIL {failure}")
        else:
            print("  OK: the built-in path needs nothing from this machine")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
