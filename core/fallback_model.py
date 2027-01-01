"""Совместимый шим: модуль перенесён в :mod:`core.models.fallback_model`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.fallback_model", run_name="__main__", alter_sys=True)
else:
    from core.models import fallback_model as _target

    sys.modules[__name__] = _target
