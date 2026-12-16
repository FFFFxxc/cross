"""Use the same album-wide caption decision for generation and both destinations."""
import re
from copy import copy

from .selection import sanitize_message_text
from .state import QueueItem


def excluded(source: str) -> bool:
    return source.strip().lstrip("@").casefold() == "anime_edit_videoo"


def _message_text(message, *, source: str) -> tuple[str, list]:
    text = (
        getattr(message, "raw_text", None)
        or getattr(message, "message", None)
        or ""
    )
    return sanitize_message_text(
        text,
        list(getattr(message, "entities", None) or []),
        source=source,
    )


def clean_parts(item: QueueItem, messages) -> list[tuple[str, list]]:
    return [_message_text(m, source=item.source) for m in messages]


def allows_caption(item: QueueItem, parts: list[tuple[str, list]]) -> bool:
    if excluded(item.source) or not parts or item.ai_caption_status == "dismissed":
        return False
    for text, _ in parts:
        if not text.strip():
            continue
        if (item.media_kind != "image" or item.content_category != "content"
                or not re.fullmatch(r"\s*#\w+(?:\s+#\w+)*\s*", text)):
            return False
    return True


def publication_texts(item: QueueItem, messages) -> list[tuple[str, list]]:
    parts = clean_parts(item, messages)
    if not item.ai_caption or not allows_caption(item, parts):
        return parts
    # In albums prefer the existing caption slot. Never duplicate the AI line.
    index = next((i for i, (text, _) in enumerate(parts) if text.strip()), 0)
    tags, entities = parts[index]
    prefix = item.ai_caption.strip()
    if tags.strip():
        prefix += "\n\n"
        shift = len(prefix.encode("utf-16-le")) // 2
        shifted = [copy(entity) for entity in entities]
        for entity in shifted:
            entity.offset += shift
        parts[index] = prefix + tags.rstrip(), shifted
    else:
        parts[index] = prefix, []
    return parts
