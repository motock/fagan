"""Held PR-comment guidance route for app/dashboard.py (ftc-08).

``POST /api/plans/{plan}/stories/{story}/guidance/{guidance_id}`` with the body
``{"action": "approve" | "dismiss"}``. The route maps the service's result onto
a status code and writes nothing itself:
:func:`pipeline.story_guidance.settle_held_guidance` owns the authorisation
(``plan:approve``), the change, and the audit record.

The chat origin is refused before any change. Every answer is a fixed detail
or the outcome token, so no guidance text reaches a response.
"""

from __future__ import annotations

import importlib
from typing import Any

from fastapi import Header, HTTPException

from app.auth import refuse_chat_origin
from pipeline.story_guidance import settle_held_guidance

_NOT_FOUND_DETAIL = "Not found"
_BAD_ARGUMENT_DETAIL = "invalid guidance decision"
_NOT_AUTHORIZED_DETAIL = "not authorized: plan:approve"

#: Status and fixed detail for each refusal reason the service returns. A
#: reason outside this set is answered as the one opaque 404.
_REFUSALS: dict[str, tuple[int, Any]] = {
    "not_authorized": (403, _NOT_AUTHORIZED_DETAIL),
    "not_found": (404, _NOT_FOUND_DETAIL),
    "no_such_story": (404, _NOT_FOUND_DETAIL),
    "no_such_plan": (404, _NOT_FOUND_DETAIL),
    "bad_argument": (400, _BAD_ARGUMENT_DETAIL),
    "story_closed": (409, {"reason": "story_closed"}),
    "locked": (409, {"reason": "locked"}),
    "queue_full": (409, {"reason": "queue_full"}),
}


def _store() -> Any:
    """The dashboard's record store, looked up at call time like the story routes do."""
    return importlib.import_module("app.dashboard")._store


def settle_guidance_route(
    plan_name: str,
    story_key: str,
    guidance_id: str,
    body: dict[str, Any],
    x_pipeline_origin: str | None = Header(default=None, alias="X-Pipeline-Origin"),
) -> dict[str, Any]:
    """Approve or dismiss guidance a team leader must decide on before it applies."""
    refuse_chat_origin(x_pipeline_origin)
    action = body.get("action")
    # A non-string action is refused as bad_argument, the same answer as an unknown one.
    result = settle_held_guidance(
        plan_name, story_key, guidance_id, action if isinstance(action, str) else "", store=_store()
    )
    if result.get("ok") is True:
        return {"ok": True, "outcome": result.get("outcome")}
    status, detail = _REFUSALS.get(result.get("reason") or "", (404, _NOT_FOUND_DETAIL))
    raise HTTPException(status_code=status, detail=detail)
