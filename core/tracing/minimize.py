"""Content-free projection shared by local and remote trace exporters."""

import re

_IDENTIFIER = re.compile(r'(?:trace|span)_[0-9a-f]{16,32}')
_TIMESTAMP = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})')
_TYPES = frozenset({'agent', 'function', 'generation', 'response', 'handoff', 'guardrail', 'custom', 'mcp_tools', 'speech', 'transcription', 'speech_group'})


def minimize_export(data):
    if not isinstance(data, dict) or data.get('object') not in ('trace', 'trace.span'):
        return None
    result = {'object': data['object']}
    for key in ('id', 'trace_id', 'parent_id'):
        value = data.get(key)
        if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
            result[key] = value
    if 'id' not in result:
        return None
    for key in ('started_at', 'ended_at'):
        value = data.get(key)
        if isinstance(value, str) and _TIMESTAMP.fullmatch(value):
            result[key] = value
    if result['object'] == 'trace.span':
        if 'trace_id' not in result:
            return None
        span = data.get('span_data')
        kind = span.get('type') if isinstance(span, dict) else None
        result['span_data'] = {'type': kind if isinstance(kind, str) and kind in _TYPES else 'custom'}
        if data.get('error') is not None:
            result['error'] = {'message': 'Span failed'}
    return result
