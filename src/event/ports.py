"""Common exceptions and protocol interfaces for event automation."""

from __future__ import annotations

from typing import Any, Optional, Protocol

import numpy as np


class EventError(RuntimeError):
    """Base error for event automation failures."""


class EventRecognitionError(EventError):
    """Raised when the event screen cannot be classified safely."""


class EventInputError(EventError):
    """Raised when an input command cannot be delivered safely."""


class EventEndedError(EventError):
    """Raised when an event has passed its configured end time."""


class DeviceLike(Protocol):
    """Minimal 1280x720 device interface shared by ADBController and UnifiedDevice."""

    def capture_frame(self) -> Optional[np.ndarray]:
        ...

    def tap(self, x: int, y: int, delay: float = 0.5) -> bool:
        ...


class EventObserver(Protocol):
    """Reads language-independent event state from the game screen."""

    def observe(self) -> Any:
        ...

    def verify_fever_activated(self, timeout_sec: float = 3.0) -> bool:
        ...


class EventExecutor(Protocol):
    """Executes event actions through ADB or Win32 input adapters."""

    def tap_point(self, point: tuple[int, int]) -> None:
        ...

    def tap_fever(self, observation: Any) -> None:
        ...

    def open_bag(self, observation: Any) -> None:
        ...

    def clear_bag(self, observation: Any = None) -> None:
        ...

    def close_bag(self) -> None:
        ...

    def open_upgrade(self, observation: Any) -> None:
        ...

    def tap_first_upgrade(self, observation: Any = None) -> None:
        ...

    def close_upgrade(self) -> None:
        ...

    def open_challenge(self, observation: Any) -> None:
        ...

    def start_challenge(self, observation: Any = None) -> None:
        ...

    def tap_mission(self) -> None:
        ...

    def close_popup(self, observation: Any) -> None:
        ...
