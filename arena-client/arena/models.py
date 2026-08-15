"""Live model catalog extraction and filtering.

Arena embeds its current model catalog inside the ``/text/direct`` page as a
Next.js Flight payload (``self.__next_f.push([1, "..."])`` segments). The
catalog is always discovered from the live page — never a static list.

Decode pipeline (verified against the live arena.ai page, 2026-08):

1. Find every ``self.__next_f.push([1, "<flight>"]);`` JS string in the HTML.
   The payload is JSON-escaped, so ``json.loads`` of the ``[1, "..."]`` array
   yields the flight string (also JSON-escaped for Next.js's own framing).
2. Pick the largest segment containing ``initialModels``.
3. Locate ``"initialModels":[`` inside it and extract the balanced JSON array
   with an escape-aware bracket counter.
4. ``json.loads`` that slice to get the raw catalog rows.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional

from .exceptions import DiscoveryError
from .protocol import RawModelEntry

_PUSH_PREFIX = "self.__next_f.push([1,\""

#: ``rankByModality.chat`` values above this are treated as "unranked"
#: (Arena uses ``Number.MAX_SAFE_INTEGER`` == 9007199254740991).
MAX_RANK = 100_000


@dataclass(frozen=True)
class ArenaModel:
    """A user-facing chat model from the live Arena Direct catalog."""

    id: str
    name: str
    display_name: str
    organization: str
    provider: str
    chat_rank: Optional[int]
    supports_text: bool = True
    supports_image_input: bool = False
    user_selectable: bool = True

    @property
    def label(self) -> str:
        org = f" ({self.organization})" if self.organization else ""
        return f"{self.display_name}{org}"


#: Backwards-compatible alias used by ``arena.__init__``.
ModelInfo = ArenaModel


def _find_push_segments(html: str) -> List[str]:
    """Return every ``[1, "<flight>"]`` array literal from the page."""
    segments: List[str] = []
    start = 0
    while True:
        i = html.find(_PUSH_PREFIX, start)
        if i == -1:
            break
        s = i + len(_PUSH_PREFIX) - 1  # index of the opening double-quote
        j = s + 1
        while j < len(html):
            c = html[j]
            if c == "\\":
                j += 2
                continue
            if c == '"':
                break
            j += 1
        if j >= len(html):
            break
        # Include the closing ']' so "[1,"..."]" is valid JSON.
        end = j + 1
        if end < len(html) and html[end] == "]":
            end += 1
        segments.append(html[i + len("self.__next_f.push("): end])
        start = j + 1
    return segments


def _decode_flight(html: str) -> str:
    """Return the decoded Flight string that holds ``initialModels``."""
    best: Optional[str] = None
    for segment in _find_push_segments(html):
        try:
            array = json.loads(segment)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if not isinstance(array, list) or len(array) < 2:
            continue
        payload = array[1]
        if isinstance(payload, str) and "initialModels" in payload:
            if best is None or len(payload) > len(best):
                best = payload
    if best is None:
        raise DiscoveryError("initialModels catalog not found in the arena.ai page")
    return best


def _json_array_end(text: str, bracket_index: int) -> int:
    """Index of the ``]`` matching the ``[`` at ``bracket_index``."""
    depth = 0
    in_string = False
    escaped = False
    i = bracket_index
    while i < len(text):
        c = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
        else:
            if c == '"':
                in_string = True
            elif c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return -1


def _extract_catalog_array(flight: str) -> List[Dict[str, Any]]:
    marker = '"initialModels":['
    index = flight.find(marker)
    if index == -1:
        raise DiscoveryError("'initialModels' marker not found in Flight payload")
    bracket = index + len(marker) - 1  # index of the '[' itself
    end = _json_array_end(flight, bracket)
    if end == -1:
        raise DiscoveryError("initialModels array is not balanced in the page")
    try:
        parsed = json.loads(flight[bracket : end + 1])
    except json.JSONDecodeError as exc:
        raise DiscoveryError(f"initialModels array failed to parse: {exc}") from exc
    if not isinstance(parsed, list):
        raise DiscoveryError("initialModels is not a JSON array")
    return parsed


def parse_initial_models(html: str) -> List[RawModelEntry]:
    """Parse every raw catalog row out of the /text/direct page HTML."""
    flight = _decode_flight(html)
    rows = _extract_catalog_array(flight)
    return [RawModelEntry.from_dict(row) for row in rows]


def is_chat_usable(entry: RawModelEntry) -> bool:
    """True when ``entry`` is a selectable, text-output chat model."""
    if not entry.user_selectable:
        return False
    capabilities = entry.capabilities or {}
    output = capabilities.get("outputCapabilities") or {}
    if output.get("text") is not True:
        return False
    chat_rank = entry.rank_by_modality.get("chat")
    if chat_rank is None or chat_rank >= MAX_RANK:
        return False
    return True


def supports_image_input(entry: RawModelEntry) -> bool:
    capabilities = entry.capabilities or {}
    input_caps = capabilities.get("inputCapabilities") or {}
    return bool(input_caps.get("image"))


def _sort_key(entry: RawModelEntry):
    rank = entry.rank_by_modality.get("chat")
    return (rank if rank is not None else MAX_RANK, entry.public_name or "", entry.id or "")


def select_chat_models(entries: Iterable[RawModelEntry]) -> List[ArenaModel]:
    """Filter + dedupe raw rows into the CLI's user-facing model list.

    Dedupe rule: Arena lists several revisions of the same model under the same
    ``publicName`` (distinct UUID ids). Keep the highest-ranked revision.
    """
    usable = [e for e in entries if is_chat_usable(e)]
    usable.sort(key=_sort_key)

    best_by_name: Dict[str, RawModelEntry] = {}
    for entry in usable:
        key = entry.public_name or entry.display_name or entry.id
        if key not in best_by_name:
            best_by_name[key] = entry

    models: List[ArenaModel] = []
    for entry in sorted(best_by_name.values(), key=_sort_key):
        models.append(
            ArenaModel(
                id=entry.id,
                name=entry.public_name or entry.display_name,
                display_name=entry.display_name or entry.public_name,
                organization=entry.organization,
                provider=entry.provider,
                chat_rank=entry.rank_by_modality.get("chat"),
                supports_text=True,
                supports_image_input=supports_image_input(entry),
                user_selectable=True,
            )
        )
    return models


def catalog_from_html(html: str) -> List[ArenaModel]:
    """One-shot: parse the page and return the deduped chat model list."""
    return select_chat_models(parse_initial_models(html))


def find_model(models: Iterable[ArenaModel], query: str) -> Optional[ArenaModel]:
    """Match ``query`` against a model by id, public name, or display name."""
    q = query.strip().lower()
    if not q:
        return None
    for model in models:
        if q in (
            model.id.lower(),
            model.name.lower(),
            model.display_name.lower(),
            model.label.lower(),
        ):
            return model
    return None


def render_model_list(models: List[ArenaModel]) -> str:
    """Render the numbered model list shown in the CLI."""
    width = max((len(m.display_name) for m in models), default=0)
    lines = []
    for i, model in enumerate(models, start=1):
        org = f" [{model.organization}]" if model.organization else ""
        vision = " [vision]" if model.supports_image_input else ""
        rank = "" if model.chat_rank is None else f"  (rank {model.chat_rank})"
        lines.append(f"{i:>3}. {model.display_name:<{width}}{org}{vision}{rank}")
    return "\n".join(lines)
