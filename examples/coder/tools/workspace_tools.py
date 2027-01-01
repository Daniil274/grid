"""Шим совместимости: реализация перенесена в ``tools.runtime.workspace_tools``."""

import importlib
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_impl = importlib.import_module("tools.runtime.workspace_tools")
if sys.modules.get(__name__) is not None:
    sys.modules[__name__] = _impl
    globals().update(_impl.__dict__)
else:
    _source = Path(_impl.__file__).read_text(encoding="utf-8")
    exec(compile(_source, _impl.__file__, "exec"), globals())
