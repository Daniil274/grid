"""Шим совместимости: модуль перенесён в ``web_chat.files.download_origin``."""

import sys as _sys

from web_chat.files import download_origin as _impl

_sys.modules[__name__] = _impl
