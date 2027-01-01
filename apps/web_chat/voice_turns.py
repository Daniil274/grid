"""Шим совместимости: модуль перенесён в ``web_chat.media.voice_turns``."""

import sys as _sys

from web_chat.media import voice_turns as _impl

_sys.modules[__name__] = _impl
