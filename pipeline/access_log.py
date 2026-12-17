"""Keep query strings out of the uvicorn access log.

uvicorn writes the full request target into every access line, so a sign-in
callback (``/auth/callback?code=...&state=...``) or a login hint
(``/auth/login?login_hint=...``) would land in the log. No log may carry
either. The filter is applied to every path rather than a list of sensitive
ones, so the next endpoint that takes a secret in its query is covered too.
"""

from __future__ import annotations

import logging
from typing import Any, TypeGuard

ACCESS_LOGGER_NAME = "uvicorn.access"

#: What replaces the query string. Its ``?`` is the only one in the target.
QUERY_REMOVED = "?[query removed]"

#: Replaces a whole line that cannot be proven free of a request target.
UNREADABLE_LINE = "access log line removed: unexpected record shape"

#: uvicorn's access format is ``'%s - "%s %s HTTP/%s" %d'``; the request
#: target is the third argument.
_TARGET_INDEX = 2
_ACCESS_ARG_COUNT = 5


class AccessLogQueryFilter(logging.Filter):
    """Strip the query string from a ``uvicorn.access`` request target.

    Always returns ``True``: no access line is dropped, only rewritten. A
    record of an unexpected shape whose text still shows a ``?`` (or cannot
    be formatted at all) has its message replaced with a fixed line.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the record in place and keep it. Never raises."""
        try:
            args = record.args
            if _has_access_shape(args):
                record.args = _with_query_removed(args)
            else:
                _replace_if_unsafe(record)
        except Exception:  # noqa: BLE001 - a log filter must never raise
            _replace_message(record)
        return True


def install_access_log_filter() -> None:
    """Attach the query filter to ``uvicorn.access`` once; repeat calls are no-ops."""
    logger = logging.getLogger(ACCESS_LOGGER_NAME)
    if not any(isinstance(item, AccessLogQueryFilter) for item in logger.filters):
        logger.addFilter(AccessLogQueryFilter())


def _has_access_shape(args: object) -> TypeGuard[tuple[Any, ...]]:
    return (
        isinstance(args, tuple)
        and len(args) == _ACCESS_ARG_COUNT
        and isinstance(args[_TARGET_INDEX], str)
    )


def _with_query_removed(args: tuple[Any, ...]) -> tuple[Any, ...]:
    target = args[_TARGET_INDEX]
    if "?" not in target:
        return args
    path = target.partition("?")[0] + QUERY_REMOVED
    return (*args[:_TARGET_INDEX], path, *args[_TARGET_INDEX + 1 :])


def _replace_if_unsafe(record: logging.LogRecord) -> None:
    try:
        text = record.getMessage()
    except Exception:  # noqa: BLE001 - unformattable means unknown, so unsafe
        text = None
    if text is None or "?" in text:
        _replace_message(record)


def _replace_message(record: logging.LogRecord) -> None:
    record.msg = UNREADABLE_LINE
    record.args = ()
