"""The built-in path is checked on a machine that has nothing installed.

``tools/portability_check.py`` is what CI runs on three operating systems; this
keeps the same claim in the test suite, where a regression names the tool that
broke rather than a job named "portable" going red.
"""

import json
import subprocess
import sys
from pathlib import Path

from tools.portability_check import EXTERNAL, main

ROOT = Path(__file__).resolve().parent.parent


def test_the_builtin_path_needs_nothing_installed(capsys):
    assert main(["--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["failures"] == []
    # The check is only worth something if it took the programs away first.
    assert report["reachable"] == []


def test_the_round_trip_shows_the_state_machine_working(capsys):
    main(["--json"])
    report = json.loads(capsys.readouterr().out)
    tracker = report["tracker"]
    assert len(tracker["created"]) == 2
    # The dependent issue is not ready while its blocker is open, and is after.
    assert tracker["ready_before"] == [tracker["created"][0]]
    assert tracker["ready_after"] == [tracker["created"][1]]
    assert tracker["states"] == {tracker["created"][1]: "in_progress"}


def test_the_check_names_every_program_it_hides():
    # A short list would make the check pass without proving anything: these
    # are the programs a device may well not have.
    assert {"docker", "node", "git"} <= set(EXTERNAL)


def test_the_check_runs_as_the_file_ci_starts(tmp_path):
    """CI runs ``python tools/portability_check.py``: from any directory, exit 0.

    Run that way the script's own folder is on ``sys.path``, not the project's,
    so it has to put the root there itself - otherwise the check reports a
    failure of the machine that is really a failure of the way it was started.
    """
    answer = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "portability_check.py"), "--json"],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert answer.returncode == 0, answer.stderr
    assert json.loads(answer.stdout)["ok"] is True
