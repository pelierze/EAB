"""Configuration and layout loaders for the minigame event."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

EVENT_PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_EVENT_CONFIG_PATH = EVENT_PACKAGE_DIR / "event_config.json"
DEFAULT_SCREEN_LAYOUT_PATH = EVENT_PACKAGE_DIR / "screen_layout.json"


@dataclass(frozen=True)
class MinigameEventConfig:
    """Validated runtime settings for minigame event automation."""

    event_id: str = "minigame"
    enabled: bool = True
    auto_fever: bool = True
    auto_upgrade: bool = True
    auto_challenge: bool = True
    bag_check_interval_sec: float = 300.0
    poll_interval_sec: float = 2.0
    fever_rest_backoff_sec: float = 20.0
    fever_verify_timeout_sec: float = 3.0
    bag_transition_timeout_sec: float = 5.0
    upgrade_backoff_sec: float = 30.0
    upgrade_retry_sell_count: int = 3
    upgrade_effect_timeout_sec: float = 3.5
    max_upgrades_per_visit: int = 30
    challenge_backoff_sec: float = 15.0
    challenge_start_timeout_sec: float = 10.0
    challenge_retry_upgrade_count: int = 1
    mission_tap_count: int = 5
    mission_tap_interval_sec: float = 0.5
    max_consecutive_unknown: int = 5
    end_time: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.event_id:
            raise ValueError("event_id must not be empty")
        if self.bag_check_interval_sec <= 0:
            raise ValueError("bag_check_interval_sec must be positive")
        if self.poll_interval_sec <= 0:
            raise ValueError("poll_interval_sec must be positive")
        if self.fever_rest_backoff_sec < 0:
            raise ValueError("fever_rest_backoff_sec must be non-negative")
        if self.fever_verify_timeout_sec <= 0:
            raise ValueError("fever_verify_timeout_sec must be positive")
        if self.bag_transition_timeout_sec <= 0:
            raise ValueError("bag_transition_timeout_sec must be positive")
        if self.upgrade_backoff_sec < 0:
            raise ValueError("upgrade_backoff_sec must be non-negative")
        if self.upgrade_retry_sell_count < 0:
            raise ValueError("upgrade_retry_sell_count must be non-negative")
        if self.upgrade_effect_timeout_sec <= 0:
            raise ValueError("upgrade_effect_timeout_sec must be positive")
        if self.max_upgrades_per_visit < 1:
            raise ValueError("max_upgrades_per_visit must be at least 1")
        if self.challenge_backoff_sec < 0:
            raise ValueError("challenge_backoff_sec must be non-negative")
        if self.challenge_start_timeout_sec <= 0:
            raise ValueError("challenge_start_timeout_sec must be positive")
        if self.challenge_retry_upgrade_count < 0:
            raise ValueError("challenge_retry_upgrade_count must be non-negative")
        if self.mission_tap_count < 0:
            raise ValueError("mission_tap_count must be non-negative")
        if self.mission_tap_interval_sec <= 0:
            raise ValueError("mission_tap_interval_sec must be positive")
        if self.max_consecutive_unknown < 1:
            raise ValueError("max_consecutive_unknown must be at least 1")


def load_event_config(path: Optional[Path] = None) -> MinigameEventConfig:
    """Load and validate minigame event configuration from JSON."""
    target = Path(path) if path is not None else DEFAULT_EVENT_CONFIG_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {target}")
    return MinigameEventConfig(
        event_id=str(raw.get("event_id", "minigame")),
        enabled=bool(raw.get("enabled", True)),
        auto_fever=bool(raw.get("auto_fever", True)),
        auto_upgrade=bool(raw.get("auto_upgrade", True)),
        auto_challenge=bool(raw.get("auto_challenge", True)),
        bag_check_interval_sec=float(raw.get("bag_check_interval_sec", 300.0)),
        poll_interval_sec=float(raw.get("poll_interval_sec", 2.0)),
        fever_rest_backoff_sec=float(raw.get("fever_rest_backoff_sec", 20.0)),
        fever_verify_timeout_sec=float(raw.get("fever_verify_timeout_sec", 3.0)),
        bag_transition_timeout_sec=float(raw.get("bag_transition_timeout_sec", 5.0)),
        upgrade_backoff_sec=float(raw.get("upgrade_backoff_sec", 30.0)),
        upgrade_retry_sell_count=int(raw.get("upgrade_retry_sell_count", 3)),
        upgrade_effect_timeout_sec=float(raw.get("upgrade_effect_timeout_sec", 3.5)),
        max_upgrades_per_visit=int(raw.get("max_upgrades_per_visit", 30)),
        challenge_backoff_sec=float(raw.get("challenge_backoff_sec", 15.0)),
        challenge_start_timeout_sec=float(raw.get("challenge_start_timeout_sec", 10.0)),
        challenge_retry_upgrade_count=int(raw.get("challenge_retry_upgrade_count", 1)),
        mission_tap_count=int(raw.get("mission_tap_count", 5)),
        mission_tap_interval_sec=float(raw.get("mission_tap_interval_sec", 0.5)),
        max_consecutive_unknown=int(raw.get("max_consecutive_unknown", 5)),
        end_time=raw.get("end_time"),
    )


def load_screen_layout(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load 1280x720 screen layout specification from JSON."""
    target = Path(path) if path is not None else DEFAULT_SCREEN_LAYOUT_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {target}")
    return raw
