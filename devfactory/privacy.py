"""Set tracing policy before importing LangGraph or creating a worker process."""

import os


def local_environment(parent):
    env = {k: v for k, v in parent.items() if not k.startswith(("LANGSMITH_", "LANGCHAIN_", "OTEL_"))}
    port = int(parent.get("DEV_FACTORY_TRACE_PROBE_PORT", "9"))
    if not 1 <= port <= 65535:
        raise ValueError("invalid loopback probe port")
    sink = f"http://127.0.0.1:{port}"
    env.update(
        LANGSMITH_ENDPOINT=sink,
        LANGCHAIN_ENDPOINT=sink,
        OTEL_EXPORTER_OTLP_ENDPOINT=sink,
        LANGSMITH_TRACING="false",
        LANGCHAIN_TRACING="false",
        LANGCHAIN_TRACING_V2="false",
        TRACE_TO_LANGSMITH="false",
        CLAUDE_CODE_ENABLE_TELEMETRY="0",
        DISABLE_TELEMETRY="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        OTEL_SDK_DISABLED="true",
    )
    return env


def disable_exports():
    effective = local_environment(os.environ)
    for key in set(os.environ) - effective.keys():
        del os.environ[key]
    os.environ.update(effective)
