"""Logging setup shared by the API process."""

import logging

from kyfab.core.context import current_request_id


def redact_access_log_path(path: str) -> str:
    """Remove OIDC callback query values before logging an access line."""

    if "/auth/oidc/callback" not in path or "?" not in path:
        return path
    return f"{path.split('?', 1)[0]}?<redacted>"


class RedactAccessLogFilter(logging.Filter):
    """Prevent Uvicorn access logs from recording provider code/state query values."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            path = args[2]
            if isinstance(path, str):
                updated = list(args)
                updated[2] = redact_access_log_path(path)
                record.args = tuple(updated)
        return True


class RequestIdFilter(logging.Filter):
    """Attach the request ID from the task context to log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.__dict__["request_id"] = current_request_id() or "-"
        return True


def configure_logging(level: str) -> None:
    """Configure a compact, request-correlated log format."""

    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s request_id=%(request_id)s %(message)s"
        )
    )
    handler.addFilter(RequestIdFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.getLevelNamesMapping().get(level.upper(), logging.INFO))
    access_logger = logging.getLogger("uvicorn.access")
    if not any(
        isinstance(log_filter, RedactAccessLogFilter) for log_filter in access_logger.filters
    ):
        access_logger.addFilter(RedactAccessLogFilter())
