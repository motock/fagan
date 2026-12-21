"""Tool-call markup normalization for the chat loop.

The chat model sometimes writes its own ``<tool_call>`` token in place of the
opening ``[`` of a call, and it may wrap the canonical block in
``<tool_call>``...``</tool_call>``. On the hosted chat it answered with::

    Retrying now.<tool_call>TOOL_CALL]{"name": "health", "args": {}}[/TOOL_CALL]

``_parse_tool_calls`` matches only the literal ``[TOOL_CALL]`` opener, so that
reply parsed to no calls, and the raw markup was shown as the final answer.
These functions rewrite the variant spelling to the canonical tags before the
parser, the stall guard and the turn-cap reply see the text. Nothing else is
rewritten.
"""
from __future__ import annotations

import re

# ``<tool_call>`` matched case-insensitively; ``TOOL_CALL]`` is exact.
_VARIANT_OPENER = re.compile(r"(?i:<tool_call>)\s*\[?TOOL_CALL\]")
_VARIANT_CLOSER = re.compile(r"\[/TOOL_CALL\]\s*(?i:</tool_call>)")
_CALL_BLOCK = re.compile(r"\[TOOL_CALL\].*?\[/TOOL_CALL\]", re.DOTALL)


def normalize_tool_call_markup(text: str) -> str:
    """Return *text* with variant call tags rewritten to the canonical ones."""
    text = _VARIANT_OPENER.sub("[TOOL_CALL]", text)
    return _VARIANT_CLOSER.sub("[/TOOL_CALL]", text)


def strip_tool_call_markup(text: str) -> str:
    """Return *text* with every call block removed and the rest stripped."""
    return _CALL_BLOCK.sub("", normalize_tool_call_markup(text)).strip()
