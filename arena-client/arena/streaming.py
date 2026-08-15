"""Parser for Arena's create-evaluation stream.

Wire format (verified against the live JS bundle, 2026-08): the response body
is newline-delimited lines of the form ``<participant><part>`` where
``participant`` is a single character (``a`` = model A, ``b`` = model B) and
``part`` is an AI SDK v4 chunk ``<code>:<json>``. The codes are:

======  ===================  ===========================================
code    name                 payload
======  ===================  ===========================================
0       text                 string
2       data                 array
3       error                string
8       message_annotations  array
9       tool_call            object
a       tool_result          object
b       tool_call_streaming_start  object
c       tool_call_delta      object
d       finish_message       {finishReason, usage?}
e       finish_step          {finishReason, isContinued?}
f       start_step           {messageId}
g       reasoning            string
h       source               object
i       redacted_reasoning   {data}
j       reasoning_signature  {signature}
k       file                 {data, mimeType}
======  ===================  ===========================================

A line whose payload contains ``hasArenaError`` is a participant-level error.
A ``finish_message`` with ``finishReason == "error"`` is also an error.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterator, List, Optional

#: Substring the server puts in a streamed line to signal an error.
ERROR_MARKER = "hasArenaError"

#: AI SDK v4 part codes -> canonical event type.
PART_CODES = {
    "0": "text",
    "2": "data",
    "3": "error",
    "8": "message_annotations",
    "9": "tool_call",
    "a": "tool_result",
    "b": "tool_call_streaming_start",
    "c": "tool_call_delta",
    "d": "finish_message",
    "e": "finish_step",
    "f": "start_step",
    "g": "reasoning",
    "h": "source",
    "i": "redacted_reasoning",
    "j": "reasoning_signature",
    "k": "file",
}

#: Event types that mean "this participant is done". Mirrors the browser: only
#: ``finish_message`` triggers completion; ``finish_step`` is not terminal.
FINISH_EVENTS = {"finish_message", "finish"}


@dataclass(frozen=True)
class StreamEvent:
    participant: str  # "a" | "b" | ""
    type: str  # one of PART_CODES values + "finish"/"error"
    value: Any = None
    raw: str = ""

    @property
    def is_finish(self) -> bool:
        return self.type in FINISH_EVENTS

    @property
    def is_error(self) -> bool:
        return self.type == "error"

    @property
    def text(self) -> str:
        if isinstance(self.value, str):
            return self.value
        return ""


def _pick_string(value: Any, keys: List[str]) -> Optional[str]:
    """Text parts may be a JSON string or a dict carrying a text-ish key."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in keys:
            candidate = value.get(key)
            if isinstance(candidate, str):
                return candidate
    return None


def _parse_part(payload: str) -> Optional[tuple]:
    """Parse ``<code>:<json>`` -> ``(event_type, value)`` or ``None``."""
    sep = payload.find(":")
    if sep == -1:
        return None
    code = payload[:sep]
    event_type = PART_CODES.get(code)
    if event_type is None:
        return None
    raw_json = payload[sep + 1 :]
    if not raw_json:
        value: Any = None
    else:
        try:
            value = json.loads(raw_json)
        except json.JSONDecodeError:
            return None

    if event_type == "text":
        text = _pick_string(value, ["text", "textDelta"])
        return ("text", text) if text is not None else None
    if event_type == "reasoning":
        text = _pick_string(value, ["reasoning", "thinking", "text"])
        return ("reasoning", text) if text is not None else None
    if event_type == "error":
        message = _pick_string(value, ["error", "message"])
        return "error", (message if message is not None else value)
    if event_type == "finish_message":
        if isinstance(value, dict) and value.get("finishReason") == "error":
            return "error", value
        return "finish", value
    if event_type == "finish_step":
        # Not terminal in the browser; surface it, mark error if it says so.
        if isinstance(value, dict) and value.get("finishReason") == "error":
            return "error", value
        return "finish_step", value
    return event_type, value


def iter_stream_events(lines: Iterator[str]) -> Iterator[StreamEvent]:
    """Yield :class:`StreamEvent` for each line of the stream.

    Accepts both the bare wire format (``a0:{...}``) and SSE-framed lines
    (``data: a0:{...}``) for robustness.
    """
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("data:"):
            stripped = stripped[5:].lstrip()
        if not stripped:
            continue
        participant = stripped[0]
        payload = stripped[1:]
        if not payload:
            continue
        if ERROR_MARKER in payload:
            yield StreamEvent(participant, "error", value=None, raw=stripped)
            continue
        parsed = _parse_part(payload)
        if parsed is None:
            continue
        event_type, value = parsed
        yield StreamEvent(participant, event_type, value=value, raw=stripped)


def stream_text_for(events: Iterator[StreamEvent], participant: str = "a") -> List[str]:
    """Collect the full text for one participant from an event stream."""
    parts: List[str] = []
    for event in events:
        if event.participant and event.participant != participant:
            continue
        if event.type == "text" and event.value is not None:
            parts.append(event.value)
    return parts
