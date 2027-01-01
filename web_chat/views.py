"""Шим совместимости: модуль перенесён в ``web_chat.files.views``."""

import sys as _sys

from web_chat.files import views as _impl

_sys.modules[__name__] = _impl
