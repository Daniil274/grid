"""Шим совместимости: модуль перенесён в ``web_chat.files.chunked_uploads``."""

import sys as _sys

from web_chat.files import chunked_uploads as _impl

_sys.modules[__name__] = _impl
