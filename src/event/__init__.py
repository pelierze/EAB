"""Event automation package for Epic7 Assist Bot."""

from .ports import (
    DeviceLike,
    EventEndedError,
    EventError,
    EventExecutor,
    EventInputError,
    EventObserver,
    EventRecognitionError,
)
from .registry import ACTIVE_EVENT_ID, load_event_module

__all__ = [
    "ACTIVE_EVENT_ID",
    "DeviceLike",
    "EventEndedError",
    "EventError",
    "EventExecutor",
    "EventInputError",
    "EventObserver",
    "EventRecognitionError",
    "load_event_module",
]
