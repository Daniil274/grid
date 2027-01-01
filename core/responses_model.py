"""Совместимый шим: модуль перенесён в :mod:`core.models.responses_model`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.responses_model", run_name="__main__", alter_sys=True)
else:
    from core.models import responses_model as _target

    sys.modules[__name__] = _target
