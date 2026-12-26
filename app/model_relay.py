"""The operator's model relay: the one plain ``http`` address a provider client may call.

A deployment can put a relay between its jobs and the model providers. The operator names it with
``PIPELINE_MODEL_RELAY_ORIGIN``; a plan, a story, a setting or a request cannot. A provider client
accepts an ``http`` address only when it is this exact origin; every other address keeps the
client's own checks.
"""
from __future__ import annotations

import os
import re

MODEL_RELAY_ORIGIN_ENV = "PIPELINE_MODEL_RELAY_ORIGIN"

_ORIGIN = re.compile(r"http://[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?:([1-9][0-9]{0,4})")
_MAX_PORT = 65535


class ModelRelayOriginError(ValueError):
    """``PIPELINE_MODEL_RELAY_ORIGIN`` is set and is not an allowed origin; never echoes the value."""


def relay_origin() -> str | None:
    """The operator's relay origin, or None when unset or empty. Read on every call."""
    value = os.environ.get(MODEL_RELAY_ORIGIN_ENV, "")
    if value == "":
        return None
    match = _ORIGIN.fullmatch(value)
    if match is None or int(match[2]) > _MAX_PORT:
        raise ModelRelayOriginError(
            f"{MODEL_RELAY_ORIGIN_ENV} must be http://<host>:<port>, in lower case, with no "
            "path, query, fragment or userinfo; the value is refused and not logged"
        )
    return value


def relay_path(url: str) -> str | None:
    """The path of ``url`` below the relay origin ("" for the origin itself), or None elsewhere."""
    origin = relay_origin()
    if origin is None or not (url == origin or url.startswith(origin + "/")):
        return None
    return url[len(origin):]
