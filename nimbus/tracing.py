import json
import os
import re
import threading

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter, SpanExportResult

from nimbus.config import ROOT

SECRET_RE = re.compile(r"(Bearer\s+\S+|gsk_[A-Za-z0-9]+|sk-[A-Za-z0-9-]{10,})")


def redact(text):
    return SECRET_RE.sub("[REDACTED]", text) if isinstance(text, str) else text


class JsonlExporter(SpanExporter):
    """Копия всех спанов в файл: из него делается экспорт трасс для отчёта."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def export(self, spans):
        with self.lock, open(self.path, "a", encoding="utf-8") as f:
            for s in spans:
                f.write(json.dumps({
                    "trace_id": format(s.context.trace_id, "032x"),
                    "span_id": format(s.context.span_id, "016x"),
                    "parent_id": format(s.parent.span_id, "016x") if s.parent else None,
                    "name": s.name,
                    "start_ns": s.start_time, "end_ns": s.end_time,
                    "duration_ms": round((s.end_time - s.start_time) / 1e6, 2),
                    "status": s.status.status_code.name,
                    "attributes": {k: redact(v) for k, v in dict(s.attributes or {}).items()},
                    "events": [{"name": e.name, "attributes": dict(e.attributes or {})} for e in s.events],
                }, ensure_ascii=False) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass


_provider = None


def setup_tracing(service_name):
    global _provider
    if _provider:
        return
    _provider = TracerProvider(resource=Resource.create({"service.name": service_name,
                                                         "openinference.project.name": "nimbus-hw3"}))
    path = os.environ.get("TRACE_FILE", str(ROOT / "var" / "traces" / "spans.jsonl"))
    _provider.add_span_processor(SimpleSpanProcessor(JsonlExporter(path)))
    endpoint = os.environ.get("OTLP_ENDPOINT")  # например http://127.0.0.1:6006/v1/traces (Phoenix)
    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        _provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(_provider)


def tracer():
    return trace.get_tracer("nimbus")
