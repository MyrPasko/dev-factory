"""Set tracing policy before importing LangGraph or creating a worker process."""

import os


# Claude exports these bindings to its shell tools, hooks and subprocesses.
_PARENT_SESSION = {
    "CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_PARENT_SESSION_ID", "CLAUDE_CODE_BRIDGE_SESSION_ID",
    "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_TASK_LIST_ID", "CLAUDE_ENV_FILE", "CLAUDE_PROJECT_DIR",
    "TRACEPARENT", "TRACESTATE", "BAGGAGE", "traceparent", "tracestate", "baggage", "BETA_TRACING_ENDPOINT",
}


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
        ENABLE_BETA_TRACING_DETAILED="0",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        OTEL_SDK_DISABLED="true",
    )
    return env


def repository_test_environment(parent):
    """Permit in-process telemetry in tests while keeping exporters disabled."""
    env = local_environment(parent)
    env.update(OTEL_SDK_DISABLED="false", OTEL_TRACES_EXPORTER="none",
               OTEL_METRICS_EXPORTER="none", OTEL_LOGS_EXPORTER="none")
    return env


def worker_environment(parent):
    env = local_environment(parent)
    for key in _PARENT_SESSION | {"DEV_FACTORY_JIRA_AUTHORIZATION"}:
        env.pop(key, None)
    return env


def disable_exports():
    effective = local_environment(os.environ)
    for key in set(os.environ) - effective.keys():
        del os.environ[key]
    os.environ.update(effective)
