"""Совместимый шим: модуль перенесён в :mod:`core.models.bounded_model`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.bounded_model", run_name="__main__", alter_sys=True)
else:
    from core.models import bounded_model as _target

    sys.modules[__name__] = _target
