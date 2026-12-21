"""Logging setup shared by the API process."""

import logging

from kyfab.core.context import current_request_id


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
