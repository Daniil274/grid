"""Совместимый шим: модуль перенесён в :mod:`core.tracker.service`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.tracker.service", run_name="__main__", alter_sys=True)
else:
    from core.tracker import service as _target

    sys.modules[__name__] = _target
