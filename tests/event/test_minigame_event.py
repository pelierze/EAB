"""Unit tests for the minigame event skeleton, policy, and state machine."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from src.event import ACTIVE_EVENT_ID, load_event_module
from src.event.events.minigame import (
    MinigameAction,
    MinigameEventBot,
    MinigameEventConfig,
    MinigameObservation,
    MinigamePolicy,
    MinigameScreenState,
    load_event_config,
    load_screen_layout,
)


class FakeClock:
    """Deterministic monotonic clock for policy and bot tests."""

    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestMinigameEventRegistryAndConfig(unittest.TestCase):
    def test_load_event_module_resolves_minigame(self):
        module = load_event_module(ACTIVE_EVENT_ID)
        self.assertIs(module.MinigameEventBot, MinigameEventBot)
        self.assertIs(module.MinigamePolicy, MinigamePolicy)

    def test_load_event_module_rejects_invalid_ids(self):
        for bad_id in ("", "../secret", "a/b", "a\\b", "a.b", "123invalid"):
            with self.subTest(bad_id=bad_id), self.assertRaises(ValueError):
                load_event_module(bad_id)

    def test_load_default_config_and_layout(self):
        config = load_event_config()
        self.assertEqual(config.event_id, "minigame")
        self.assertFalse(config.enabled)
        self.assertEqual(config.bag_check_interval_sec, 300.0)
        self.assertEqual(config.poll_interval_sec, 2.0)
        self.assertEqual(config.fever_rest_backoff_sec, 20.0)
        self.assertEqual(config.max_consecutive_unknown, 5)
        self.assertIsNone(config.end_time)

        layout = load_screen_layout()
        self.assertEqual(layout["reference_resolution"], [1280, 720])
        self.assertIn("rois", layout)
        self.assertIn("templates", layout)
        self.assertIn("masks", layout)
        self.assertIn("thresholds", layout)

    def test_config_validation_rejects_non_positive_intervals(self):
        with self.assertRaises(ValueError):
            MinigameEventConfig(bag_check_interval_sec=0)
        with self.assertRaises(ValueError):
            MinigameEventConfig(poll_interval_sec=-1)
        with self.assertRaises(ValueError):
            MinigameEventConfig(max_consecutive_unknown=0)

    def test_load_custom_config_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event_config.json"
            path.write_text('{"event_id": "minigame", "bag_check_interval_sec": 120}', encoding="utf-8")
            config = load_event_config(path)
            self.assertEqual(config.bag_check_interval_sec, 120.0)


class TestMinigamePolicy(unittest.TestCase):
    def setUp(self):
        self.config = MinigameEventConfig(
            bag_check_interval_sec=300.0,
            fever_rest_backoff_sec=20.0,
        )
        self.policy = MinigamePolicy(self.config, start_time=0.0)

    def test_periodic_bag_check_fires_at_five_minutes_and_resets(self):
        obs = MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        self.assertEqual(self.policy.decide(obs, now=299.9).action, MinigameAction.WAIT)
        self.assertAlmostEqual(self.policy.seconds_until_next_bag_check(299.9), 0.1)

        due = self.policy.decide(obs, now=300.0)
        self.assertEqual(due.action, MinigameAction.CHECK_BAG)
        self.assertEqual(due.reason, "periodic_bag_check")

        self.policy.mark_bag_checked(300.0)
        self.assertEqual(self.policy.decide(obs, now=599.0).action, MinigameAction.WAIT)
        self.assertEqual(self.policy.decide(obs, now=600.0).action, MinigameAction.CHECK_BAG)

    def test_bag_full_triggers_immediate_check_before_five_minutes(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.BAG_FULL,
            bag_full_indicator=True,
        )
        decision = self.policy.decide(obs, now=30.0)
        self.assertEqual(decision.action, MinigameAction.CHECK_BAG)
        self.assertEqual(decision.reason, "bag_full_detected")

    def test_fever_activates_when_ready_and_character_is_active(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            fever_ready=True,
            is_resting=False,
        )
        decision = self.policy.decide(obs, now=10.0)
        self.assertEqual(decision.action, MinigameAction.ACTIVATE_FEVER)

    def test_fever_is_skipped_when_character_is_resting(self):
        for obs in (
            MinigameObservation(
                screen_state=MinigameScreenState.MAIN_RESTING,
                fever_ready=True,
                is_resting=False,
            ),
            MinigameObservation(
                screen_state=MinigameScreenState.MAIN_ACTIVE,
                fever_ready=True,
                is_resting=True,
            ),
        ):
            decision = self.policy.decide(obs, now=10.0)
            self.assertEqual(decision.action, MinigameAction.WAIT)
            self.assertEqual(decision.reason, "resting_skip_fever")

    def test_fever_backoff_prevents_repeated_taps_until_expiry(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            fever_ready=True,
        )
        self.policy.mark_fever_no_effect(now=100.0)

        blocked = self.policy.decide(obs, now=119.0)
        self.assertEqual(blocked.action, MinigameAction.WAIT)
        self.assertEqual(blocked.reason, "fever_backoff")

        retried = self.policy.decide(obs, now=120.0)
        self.assertEqual(retried.action, MinigameAction.ACTIVATE_FEVER)


class TestMinigameEventBot(unittest.TestCase):
    def test_resting_skips_fever_without_tapping_and_records_stat(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=2.0)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        call_count = 0

        def observe_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count >= 3:
                bot.set_user_action("stop")
            return MinigameObservation(
                screen_state=MinigameScreenState.MAIN_RESTING,
                fever_ready=True,
                is_resting=True,
                fever_button_pos=(900, 600),
            )

        observer.observe.side_effect = observe_side_effect
        stats = bot.run()

        executor.tap_fever.assert_not_called()
        self.assertEqual(stats["status"], "stopped")
        self.assertEqual(stats["fever_rest_skips"], 2)

    def test_unverified_fever_tap_triggers_backoff_and_avoids_spam(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=5.0,
            fever_rest_backoff_sec=20.0,
            bag_check_interval_sec=300.0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        step = 0

        def observe_side_effect():
            nonlocal step
            step += 1
            if step >= 4:
                bot.set_user_action("stop")
            return MinigameObservation(
                screen_state=MinigameScreenState.MAIN_ACTIVE,
                fever_ready=True,
                is_resting=False,
                fever_button_pos=(900, 600),
            )

        observer.observe.side_effect = observe_side_effect
        observer.verify_fever_activated.return_value = False

        stats = bot.run()

        self.assertEqual(executor.tap_fever.call_count, 1)
        self.assertEqual(stats["fever_attempts"], 1)
        self.assertEqual(stats["fever_activations"], 0)
        self.assertEqual(stats["fever_no_effect_backoffs"], 1)
        self.assertEqual(stats["status"], "stopped")

    def test_consecutive_unknown_screens_stop_bot_safely(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=1.0, max_consecutive_unknown=2)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )
        observer.observe.return_value = MinigameObservation(screen_state=MinigameScreenState.UNKNOWN)

        stats = bot.run()

        self.assertEqual(stats["status"], "failed")
        self.assertEqual(stats["reason"], "unknown_screen_limit")
        self.assertEqual(stats["unknown_count"], 3)
        executor.tap_fever.assert_not_called()
        executor.open_bag.assert_not_called()


if __name__ == "__main__":
    unittest.main()
