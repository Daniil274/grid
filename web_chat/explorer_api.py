"""Шим совместимости: модуль перенесён в ``web_chat.files.explorer_api``."""

import sys as _sys

from web_chat.files import explorer_api as _impl

_sys.modules[__name__] = _impl
