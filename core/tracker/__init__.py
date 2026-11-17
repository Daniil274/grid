"""GRID's own task tracker: tasks, edges and history in one SQLite file.

The tools above (:mod:`tools.beads_tools`) speak to bd's command surface; this
package answers that surface natively (:mod:`core.tracker.commands`), so a
project no longer needs a bd binary, an embedded Dolt and a lock gate to keep
its tasks. bd stays as an explicit backend and as the importer of old trackers.
"""

from . import commands, export, selection, store
from .issues import BLOCKING, STATUSES, Tracker

__all__ = ["BLOCKING", "STATUSES", "Tracker", "commands", "export", "selection", "store"]
