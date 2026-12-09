"""Keep private query details out of request logs."""

import logging
import re


_STATIC_PATHS = {"/health", "/api/v1/optimize", "/api/v1/cities", "/api/v1/data/status", "/api/v1/places/search", "/api/v1/routes/metro"}


def _safe_request_path(value: str) -> str:
    path = value.split("?", 1)[0]
    if path in _STATIC_PATHS:
        return path
    if re.fullmatch(r"/api/v1/cities/[^/]+/heatmap", path):
        return "/api/v1/cities/{city}/heatmap"
    if re.fullmatch(r"/api/v1/communities/[^/]+", path):
        return "/api/v1/communities/{id}"
    return "/[redacted]"


class PrivateAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn emits (client, method, request target, HTTP version, status).
        # Suppress unrecognized record layouts instead of forwarding arbitrary request text.
        if not isinstance(record.args, tuple) or len(record.args) != 5 or record.msg != '%s - "%s %s HTTP/%s" %d':
            return False
        _, method, target, version, status = record.args
        method = method if method in ("GET", "POST", "HEAD", "OPTIONS", "PUT", "PATCH", "DELETE") else "OTHER"
        version = version if version in ("1.0", "1.1", "2", "3") else "?"
        if type(status) is not int:
            return False
        record.args = ("[redacted]", method, _safe_request_path(str(target)), version, status)
        return True
