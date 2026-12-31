"""Which tools a connection may see and call."""

from __future__ import annotations

DRAFTS = "drafts"  # read everything, prepare drafts, send nothing
FULL = "full"
MODES = (DRAFTS, FULL)

DRAFT_TOOLS = {"save_draft", "clear_draft"}

# Process-wide queues, webhooks and transfer URLs that do not know about users.
UNAVAILABLE = {
    "wait_for_events",
    "wait_for_new_message",
    "wait_for_settled_message",
    "wait_for_chat_message",
    "enable_incoming_feed",
    "disable_incoming_feed",
    "incoming_feed_status",
    "prepare_media_stream",
    "send_local_document",
    "prepare_upload",
}


def allowed(tool, mode: str) -> bool:
    """``tool`` is anything with ``name`` and ``annotations``. Unknown modes get nothing."""
    if tool.name in UNAVAILABLE:
        return False
    if mode == FULL:
        return True
    read_only = bool(tool.annotations and tool.annotations.readOnlyHint)
    return mode == DRAFTS and (read_only or tool.name in DRAFT_TOOLS)
