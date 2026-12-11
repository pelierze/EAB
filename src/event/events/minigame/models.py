"""Data models for minigame event automation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, Optional, Tuple


class MinigameScreenState(str, Enum):
    """Language-independent screen states inside the minigame event."""

    UNKNOWN = "unknown"
    MAIN_ACTIVE = "main_active"
    MAIN_RESTING = "main_resting"
    MAIN_FEVER_ACTIVE = "main_fever_active"
    BAG_FULL = "bag_full"
    BAG_OPEN = "bag_open"
    UPGRADE_OPEN = "upgrade_open"
    CHALLENGE_OPEN = "challenge_open"
    CHALLENGE_RUNNING = "challenge_running"
    CHALLENGE_RESULT = "challenge_result"
    CHALLENGE_FAILED = "challenge_failed"
    CONFIRM_POPUP = "confirm_popup"
    REWARD_POPUP = "reward_popup"


class MinigameAction(str, Enum):
    """High-level actions produced by the minigame policy."""

    WAIT = "wait"
    CHECK_BAG = "check_bag"
    CLEAR_BAG = "clear_bag"
    ACTIVATE_FEVER = "activate_fever"
    OPEN_UPGRADE = "open_upgrade"
    PERFORM_UPGRADE = "perform_upgrade"
    OPEN_CHALLENGE = "open_challenge"
    START_CHALLENGE = "start_challenge"
    CLOSE_POPUP = "close_popup"
    STOP = "stop"


@dataclass
class MinigameObservation:
    """Single frame observation result in 1280x720 logical coordinates."""

    screen_state: MinigameScreenState = MinigameScreenState.UNKNOWN
    fever_ready: bool = False
    is_resting: bool = False
    bag_full_indicator: bool = False
    upgrade_available: bool = False
    upgrade_new_badge: bool = False
    challenge_ready: bool = False
    fever_button_pos: Optional[Tuple[int, int]] = None
    bag_button_pos: Optional[Tuple[int, int]] = None
    upgrade_button_pos: Optional[Tuple[int, int]] = None
    challenge_button_pos: Optional[Tuple[int, int]] = None
    confirm_button_pos: Optional[Tuple[int, int]] = None
    timestamp: float = 0.0
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class MinigameStats:
    """Runtime statistics tracked during a minigame event session."""

    bag_checks: int = 0
    bag_clears: int = 0
    fever_attempts: int = 0
    fever_activations: int = 0
    fever_rest_skips: int = 0
    fever_no_effect_backoffs: int = 0
    upgrades_completed: int = 0
    challenges_started: int = 0
    challenges_failed: int = 0
    mission_claims: int = 0
    unknown_count: int = 0
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    elapsed_time: float = 0.0
    status: str = "idle"
    reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable snapshot of the current statistics."""
        return asdict(self)
