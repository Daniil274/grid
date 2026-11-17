"""The built-in path is checked on a machine that has nothing installed.

``tools/portability_check.py`` is what CI runs on three operating systems; this
keeps the same claim in the test suite, where a regression names the tool that
broke rather than a job named "portable" going red.
"""

import json

from tools.portability_check import EXTERNAL, main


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
