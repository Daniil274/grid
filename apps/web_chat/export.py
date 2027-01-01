"""Шим совместимости: модуль перенесён в ``web_chat.files.export``."""

import sys as _sys

from web_chat.files import export as _impl

_sys.modules[__name__] = _impl
