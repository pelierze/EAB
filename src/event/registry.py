"""Registry and dynamic loader for event-specific automation packages."""

from __future__ import annotations

from importlib import import_module
from types import ModuleType

ACTIVE_EVENT_ID = "minigame"


def load_event_module(event_id: str) -> ModuleType:
    """Load an event automation package by validated event identifier."""
    if not event_id or any(part in event_id for part in ("/", "\\", ".")) or not event_id.isidentifier():
        raise ValueError(f"Invalid event id: {event_id!r}")
    return import_module(f"src.event.events.{event_id}")
