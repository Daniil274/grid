"""Шим совместимости: модуль перенесён в ``web_chat.media.audio_ingress``."""

import sys as _sys

from web_chat.media import audio_ingress as _impl

_sys.modules[__name__] = _impl
