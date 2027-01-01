"""Совместимый шим: модуль перенесён в :mod:`core.models.model_profiles`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.model_profiles", run_name="__main__", alter_sys=True)
else:
    from core.models import model_profiles as _target

    sys.modules[__name__] = _target
