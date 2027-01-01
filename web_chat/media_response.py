"""Шим совместимости: модуль перенесён в ``web_chat.media.media_response``."""

import sys as _sys

from web_chat.media import media_response as _impl

_sys.modules[__name__] = _impl
