"""
bookbot_core/logging.py
Structured JSON logger backed by Azure Application Insights.
Every log entry includes service_name, environment, version, and correlation_id.
"""
from __future__ import annotations

import logging
import os

import structlog
from opentelemetry import trace


def configure_logging(service_name: str, version: str = "1.0.0") -> None:
    """Call once at application startup."""
    env = os.getenv("BOOKBOT_ENVIRONMENT", "dev")
    log_level = os.getenv("BOOKBOT_LOG_LEVEL", "INFO").upper()

    # Add Azure Monitor handler if connection string is set
    conn_str = os.getenv("BOOKBOT_AZURE_APP_INSIGHTS_CONNECTION_STRING", "")
    if conn_str:
        from azure.monitor.opentelemetry import configure_azure_monitor
        configure_azure_monitor(connection_string=conn_str)

    # Custom logger-name processor that tolerates loggers without a `.name`
    # attribute. structlog's built-in stdlib.add_logger_name unconditionally
    # reads logger.name, which raises AttributeError on PrintLogger (the
    # factory we use). We bind the name into the event_dict from get_logger()
    # below so this processor just promotes it.
    def _add_logger_name(logger, method_name, event_dict):
        if "logger" not in event_dict:
            name = getattr(logger, "name", None)
            if name:
                event_dict["logger"] = name
        return event_dict

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            _add_logger_name,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.UnicodeDecoder(),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, log_level, logging.INFO)
        ),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )

    # Inject static fields into every log entry
    structlog.contextvars.bind_contextvars(
        service=service_name,
        environment=env,
        version=version,
    )


def get_logger(name: str) -> structlog.BoundLogger:
    # Bind the module name into the event dict so it survives even when the
    # underlying logger factory (e.g. PrintLogger) has no .name attribute.
    return structlog.get_logger(name).bind(logger=name)


def bind_task_context(task_id: str, document_id: str | None = None) -> None:
    """Call at the start of each task to add context to all subsequent logs."""
    ctx: dict = {"task_id": task_id}
    if document_id:
        ctx["document_id"] = document_id
    # Also propagate as OTel span attribute
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attribute("bookbot.task_id", task_id)
    structlog.contextvars.bind_contextvars(**ctx)


def clear_task_context() -> None:
    structlog.contextvars.clear_contextvars()
