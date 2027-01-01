"""Шим совместимости: модуль перенесён в ``web_chat.media.voice``."""

import sys as _sys

from web_chat.media import voice as _impl

_sys.modules[__name__] = _impl
