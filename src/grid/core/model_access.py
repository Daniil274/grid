"""Совместимый шим: модуль перенесён в :mod:`core.models.model_access`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.model_access", run_name="__main__", alter_sys=True)
else:
    from core.models import model_access as _target

    sys.modules[__name__] = _target
