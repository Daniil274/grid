from core.tracing.minimize import minimize_export


def test_trace_projection_preserves_consumer_join_fields():
    trace_id = 'trace_' + 'a' * 32
    span_id = 'span_' + 'b' * 16
    parent_id = 'span_' + 'c' * 16
    stamp = '2026-01-01T10:00:00.000000+00:00'
    trace = minimize_export({'object': 'trace', 'id': trace_id, 'metadata': {'note': 'sample'}})
    span = minimize_export({'object': 'trace.span', 'id': span_id, 'trace_id': trace_id,
                            'parent_id': parent_id, 'started_at': stamp,
                            'span_data': {'type': 'function', 'input': 'sample'}})
    assert trace == {'object': 'trace', 'id': trace_id}
    assert span == {'object': 'trace.span', 'id': span_id, 'trace_id': trace['id'],
                    'parent_id': parent_id, 'started_at': stamp,
                    'span_data': {'type': 'function'}}
    assert minimize_export(span) == span


class _Exported:
    def __init__(self, data):
        self._data = data

    def export(self):
        return self._data


def test_the_local_timeline_keeps_what_its_reader_shows(tmp_path):
    """ExecutionTracer is a reader's source (timeline/server.py), not an outbound export.

    Its UI shows a span's name and its input/output, so the local database keeps
    the full export. Only exporters that leave the machine minimize.
    """
    from core.tracing.tracer import ExecutionTracer

    tracer = ExecutionTracer(tmp_path / "timeline.db")
    stamp = "2026-01-01T10:00:00+00:00"
    trace_id = "trace_" + "a" * 32
    trace = {"object": "trace", "id": trace_id, "workflow_name": "a turn", "started_at": stamp}
    span = {
        "object": "trace.span",
        "id": "span_" + "b" * 16,
        "trace_id": trace_id,
        "parent_id": None,
        "started_at": stamp,
        "ended_at": stamp,
        "span_data": {"type": "function", "name": "file_read", "input": {"filepath": "a.txt"}, "output": "hi"},
    }
    tracer.export([_Exported(trace), _Exported(span)])

    stored = tracer.get_trace(trace_id)
    assert stored["workflow_name"] == "a turn"
    node = stored["nodes"][0]
    assert node["name"] == "file_read"
    assert "a.txt" in node["input_data"]
    assert node["output_data"] == "hi"
