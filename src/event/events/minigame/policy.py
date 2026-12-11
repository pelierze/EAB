"""Decision policy for minigame bag checks, fever safeguards, and auto-upgrades."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .config import MinigameEventConfig
from .models import MinigameAction, MinigameObservation, MinigameScreenState


@dataclass(frozen=True)
class MinigameDecision:
    """Policy output pairing an action with a diagnostic reason."""

    action: MinigameAction
    reason: str


class MinigamePolicy:
    """Schedules periodic bag checks, fever activation, and upgrade checks."""

    def __init__(
        self,
        config: MinigameEventConfig,
        start_time: Optional[float] = None,
    ) -> None:
        self.config = config
        self.last_bag_check_at: Optional[float] = start_time
        self.fever_backoff_until: Optional[float] = None
        self.upgrade_backoff_until: Optional[float] = None

    def is_bag_check_due(self, now: float) -> bool:
        """Return True when the periodic bag check interval has elapsed."""
        if self.last_bag_check_at is None:
            return False
        return (now - self.last_bag_check_at) >= self.config.bag_check_interval_sec

    def seconds_until_next_bag_check(self, now: float) -> float:
        """Return remaining seconds until the next scheduled bag check."""
        if self.last_bag_check_at is None:
            return self.config.bag_check_interval_sec
        remaining = self.config.bag_check_interval_sec - (now - self.last_bag_check_at)
        return max(0.0, remaining)

    def mark_bag_checked(self, now: float) -> None:
        """Reset the periodic bag check timer after a check or clear completes."""
        self.last_bag_check_at = now

    def is_fever_in_backoff(self, now: float) -> bool:
        """Return True while fever retries are paused due to prior no-effect taps."""
        if self.fever_backoff_until is None:
            return False
        return now < self.fever_backoff_until

    def mark_fever_no_effect(self, now: float) -> None:
        """Pause fever attempts after a tap fails to activate fever (e.g. resting)."""
        self.fever_backoff_until = now + self.config.fever_rest_backoff_sec

    def clear_fever_backoff(self) -> None:
        """Clear any active fever retry backoff."""
        self.fever_backoff_until = None

    def is_upgrade_in_backoff(self, now: float) -> bool:
        """Return True while upgrade checks are paused due to insufficient currency."""
        if self.upgrade_backoff_until is None:
            return False
        return now < self.upgrade_backoff_until

    def mark_upgrade_unavailable(self, now: float) -> None:
        """Pause upgrade attempts after encountering unaffordable upgrades."""
        self.upgrade_backoff_until = now + self.config.upgrade_backoff_sec

    def clear_upgrade_backoff(self) -> None:
        """Clear any active upgrade retry backoff (e.g. after selling items)."""
        self.upgrade_backoff_until = None

    def decide(self, observation: MinigameObservation, now: float) -> MinigameDecision:
        """Choose the next minigame action from the latest screen observation."""
        if self.last_bag_check_at is None:
            self.last_bag_check_at = now

        state = observation.screen_state

        if state in (MinigameScreenState.CONFIRM_POPUP, MinigameScreenState.REWARD_POPUP):
            return MinigameDecision(MinigameAction.CLOSE_POPUP, state.value)

        if state == MinigameScreenState.BAG_OPEN:
            return MinigameDecision(MinigameAction.CLEAR_BAG, "bag_open")

        if state == MinigameScreenState.UPGRADE_OPEN:
            return MinigameDecision(MinigameAction.PERFORM_UPGRADE, "upgrade_open")

        if state == MinigameScreenState.UNKNOWN:
            return MinigameDecision(MinigameAction.WAIT, "unknown_screen")

        if state == MinigameScreenState.BAG_FULL or observation.bag_full_indicator:
            return MinigameDecision(MinigameAction.CHECK_BAG, "bag_full_detected")

        if self.is_bag_check_due(now):
            return MinigameDecision(MinigameAction.CHECK_BAG, "periodic_bag_check")

        if self.config.auto_fever and observation.fever_ready and state != MinigameScreenState.MAIN_FEVER_ACTIVE:
            if observation.is_resting or state == MinigameScreenState.MAIN_RESTING:
                return MinigameDecision(MinigameAction.WAIT, "resting_skip_fever")
            if self.is_fever_in_backoff(now):
                return MinigameDecision(MinigameAction.WAIT, "fever_backoff")
            return MinigameDecision(MinigameAction.ACTIVATE_FEVER, "fever_ready")

        if (
            self.config.auto_upgrade
            and observation.upgrade_available
            and state in (MinigameScreenState.MAIN_ACTIVE, MinigameScreenState.MAIN_RESTING)
            and not self.is_upgrade_in_backoff(now)
        ):
            return MinigameDecision(MinigameAction.OPEN_UPGRADE, "upgrade_available")

        return MinigameDecision(MinigameAction.WAIT, "idle")
