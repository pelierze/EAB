"""Unit and offline fixture regression tests for the minigame event."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from src.event import ACTIVE_EVENT_ID, load_event_module
from src.event.events.minigame import (
    MinigameAction,
    MinigameEventBot,
    MinigameEventConfig,
    MinigameObservation,
    MinigameObserver,
    MinigamePolicy,
    MinigameScreenState,
    load_event_config,
    load_screen_layout,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "tests/fixtures/event/minigame_ko_en_20261211.npz"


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
        self.assertTrue(config.enabled)
        self.assertTrue(config.auto_fever)
        self.assertEqual(config.bag_check_interval_sec, 300.0)
        self.assertEqual(config.poll_interval_sec, 2.0)
        self.assertEqual(config.fever_rest_backoff_sec, 20.0)
        self.assertEqual(config.bag_transition_timeout_sec, 5.0)
        self.assertEqual(config.max_consecutive_unknown, 5)
        self.assertIsNone(config.end_time)

        layout = load_screen_layout()
        self.assertEqual(layout["reference_resolution"], [1280, 720])
        self.assertIn("markers", layout)
        self.assertIn("color_regions", layout)
        self.assertIn("points", layout)

    def test_config_validation_rejects_non_positive_intervals(self):
        with self.assertRaises(ValueError):
            MinigameEventConfig(bag_check_interval_sec=0)
        with self.assertRaises(ValueError):
            MinigameEventConfig(poll_interval_sec=-1)
        with self.assertRaises(ValueError):
            MinigameEventConfig(bag_transition_timeout_sec=0)
        with self.assertRaises(ValueError):
            MinigameEventConfig(mission_tap_count=-1)
        with self.assertRaises(ValueError):
            MinigameEventConfig(mission_tap_interval_sec=0)
        with self.assertRaises(ValueError):
            MinigameEventConfig(max_consecutive_unknown=0)

    def test_load_custom_config_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event_config.json"
            path.write_text(
                '{"event_id": "minigame", "auto_fever": false, "bag_check_interval_sec": 120}',
                encoding="utf-8",
            )
            config = load_event_config(path)
            self.assertFalse(config.auto_fever)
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

    def test_auto_fever_disabled_never_triggers_fever_or_rest_skip(self):
        policy = MinigamePolicy(MinigameEventConfig(auto_fever=False), start_time=0.0)
        for state in (MinigameScreenState.MAIN_ACTIVE, MinigameScreenState.MAIN_RESTING):
            obs = MinigameObservation(screen_state=state, fever_ready=True, is_resting=(state == MinigameScreenState.MAIN_RESTING))
            decision = policy.decide(obs, now=10.0)
            self.assertEqual(decision.action, MinigameAction.WAIT)
            self.assertEqual(decision.reason, "idle")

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

    def test_upgrade_policy_and_backoff(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            upgrade_available=True,
            upgrade_button_pos=(66, 456),
        )
        self.assertEqual(self.policy.decide(obs, now=10.0).action, MinigameAction.OPEN_UPGRADE)

        self.policy.mark_upgrade_unavailable(now=10.0)
        self.assertEqual(self.policy.decide(obs, now=25.0).action, MinigameAction.WAIT)
        self.assertEqual(self.policy.decide(obs, now=40.0).action, MinigameAction.OPEN_UPGRADE)

        self.policy.mark_upgrade_unavailable(now=50.0)
        self.policy.clear_upgrade_backoff()
        self.assertEqual(self.policy.decide(obs, now=51.0).action, MinigameAction.OPEN_UPGRADE)

        disabled_policy = MinigamePolicy(MinigameEventConfig(auto_upgrade=False), start_time=0.0)
        self.assertEqual(disabled_policy.decide(obs, now=10.0).action, MinigameAction.WAIT)


class TestMinigameObserverLanguageIndependent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with np.load(FIXTURE_PATH) as data:
            cls.frames = {k: data[k] for k in data.files}
        cls.observer = MinigameObserver(device=None, resource_dir=ROOT)

    def test_classifies_korean_and_english_captures_accurately(self):
        expectations = {
            "main": (MinigameScreenState.MAIN_ACTIVE, False, False, False),
            "fever": (MinigameScreenState.MAIN_ACTIVE, True, False, False),
            "main_eng1": (MinigameScreenState.MAIN_ACTIVE, True, False, False),
            "main_eng2": (MinigameScreenState.MAIN_ACTIVE, True, False, False),
            "maxbag": (MinigameScreenState.BAG_FULL, False, False, True),
            "rest1": (MinigameScreenState.MAIN_RESTING, True, True, False),
            "rest2": (MinigameScreenState.MAIN_RESTING, True, True, False),
            "sellingitem": (MinigameScreenState.BAG_OPEN, False, False, False),
            "sellingitem_eng1": (MinigameScreenState.BAG_OPEN, False, False, False),
            "levelup_eng1": (MinigameScreenState.REWARD_POPUP, False, False, False),
            "fever_active_eng1": (MinigameScreenState.MAIN_FEVER_ACTIVE, False, False, False),
            "upgradeenable": (MinigameScreenState.MAIN_ACTIVE, False, False, False),
            "upgradelist": (MinigameScreenState.UPGRADE_OPEN, False, False, False),
        }
        for key, (state, fever_ready, is_resting, bag_full) in expectations.items():
            with self.subTest(key=key):
                obs = self.observer.classify_frame(self.frames[key])
                self.assertEqual(obs.screen_state, state)
                self.assertEqual(obs.fever_ready, fever_ready)
                self.assertEqual(obs.is_resting, is_resting)
                self.assertEqual(obs.bag_full_indicator, bag_full)
                if state == MinigameScreenState.BAG_OPEN:
                    self.assertTrue(obs.details.get("sell_button_active"))
                if state == MinigameScreenState.REWARD_POPUP:
                    self.assertEqual(obs.confirm_button_pos, (640, 692))
                if key == "upgradeenable":
                    self.assertTrue(obs.upgrade_available)
                    self.assertEqual(obs.upgrade_button_pos, (66, 456))
                if key in ("fever", "main_eng1"):
                    self.assertFalse(obs.upgrade_available)
                if key == "upgradelist":
                    self.assertFalse(obs.details.get("first_upgrade_red_cost"))

    def test_upgrade_red_cost_and_card_change_detection(self):
        frame = self.frames["upgradelist"].copy()
        # Simulate unaffordable red cost text inside leftmost upgrade pill (111, 616, 97, 26)
        frame[620:638, 130:195] = (30, 30, 220)
        obs = self.observer.classify_frame(frame)
        self.assertEqual(obs.screen_state, MinigameScreenState.UPGRADE_OPEN)
        self.assertTrue(obs.details.get("first_upgrade_red_cost"))

        before_card = self.observer.extract_first_upgrade_card(self.frames["upgradelist"])
        same_card = self.observer.extract_first_upgrade_card(self.frames["upgradelist"].copy())
        shifted_card = self.observer.extract_first_upgrade_card(frame)
        self.assertFalse(self.observer.card_changed(before_card, same_card))
        # Also test full card replacement (e.g. shifting next card into leftmost slot)
        replaced = self.frames["upgradelist"].copy()
        replaced[360:660, 46:252] = replaced[360:660, 252:458]
        self.assertTrue(self.observer.card_changed(before_card, self.observer.extract_first_upgrade_card(replaced)))

    def test_sell_all_button_ignores_button_lettering_changes(self):
        # Blank out the center text region of "Sell All" / "일괄 판매" and verify classification holds.
        for key in ("sellingitem", "sellingitem_eng1"):
            with self.subTest(key=key):
                frame = self.frames[key].copy()
                frame[606:646, 550:730] = 0
                obs = self.observer.classify_frame(frame)
                self.assertEqual(obs.screen_state, MinigameScreenState.BAG_OPEN)
                self.assertTrue(obs.details.get("sell_button_active"))

    def test_unrelated_frame_returns_unknown(self):
        blank = np.zeros((720, 1280, 3), dtype=np.uint8)
        obs = self.observer.classify_frame(blank)
        self.assertEqual(obs.screen_state, MinigameScreenState.UNKNOWN)

    def test_verify_fever_activated_detects_active_flame_border(self):
        fake_device = MagicMock()
        fake_device.capture_frame.side_effect = [self.frames["fever"], self.frames["fever_active_eng1"]]
        live_obs = MinigameObserver(device=fake_device, resource_dir=ROOT)
        clock = FakeClock(0.0)
        self.assertTrue(
            live_obs.verify_fever_activated(
                timeout_sec=3.0,
                poll_interval=0.4,
                clock=clock,
                sleeper=clock.advance,
            )
        )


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
                fever_button_pos=(1031, 650),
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
                fever_button_pos=(1031, 650),
            )

        observer.observe.side_effect = observe_side_effect
        observer.verify_fever_activated.return_value = False

        stats = bot.run()

        self.assertEqual(executor.tap_fever.call_count, 1)
        self.assertEqual(stats["fever_attempts"], 1)
        self.assertEqual(stats["fever_activations"], 0)
        self.assertEqual(stats["fever_no_effect_backoffs"], 1)
        self.assertEqual(stats["status"], "stopped")

    def test_full_bag_sells_returns_to_main_and_activates_charged_fever(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=2.0, bag_transition_timeout_sec=2.0)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=True, fever_button_pos=(1031, 650)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=False),
        ])

        def next_obs():
            try:
                obs = next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)
            if not obs.fever_ready and obs.screen_state == MinigameScreenState.MAIN_ACTIVE:
                bot.set_user_action("stop")
            return obs

        observer.observe.side_effect = next_obs
        observer.verify_fever_activated.return_value = True

        stats = bot.run()

        executor.open_bag.assert_called_once()
        executor.clear_bag.assert_called_once()
        executor.close_bag.assert_not_called()
        executor.tap_fever.assert_called_once()
        self.assertEqual(stats["bag_checks"], 1)
        self.assertEqual(stats["bag_clears"], 1)
        self.assertEqual(stats["fever_activations"], 1)
        self.assertEqual(stats["status"], "stopped")

    def test_empty_bag_closes_without_selling(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=2.0, bag_transition_timeout_sec=2.0)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": False}),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": False}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE),
        ])

        def next_obs():
            try:
                obs = next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)
            if obs.screen_state == MinigameScreenState.MAIN_ACTIVE:
                bot.set_user_action("stop")
            return obs

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.clear_bag.assert_not_called()
        executor.close_bag.assert_called_once()
        self.assertEqual(stats["bag_clears"], 0)
        self.assertEqual(stats["status"], "stopped")

    def test_levelup_popup_is_dismissed_and_resumes(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=2.0, bag_transition_timeout_sec=2.0)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.REWARD_POPUP, confirm_button_pos=(640, 692)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE),
        ])

        def next_obs():
            try:
                obs = next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)
            if obs.screen_state == MinigameScreenState.MAIN_ACTIVE:
                bot.set_user_action("stop")
            return obs

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.close_popup.assert_called_once()
        self.assertEqual(stats["status"], "stopped")

    def test_mission_taps_five_times_at_half_second_interval_after_sell(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            bag_transition_timeout_sec=2.0,
            mission_tap_count=5,
            mission_tap_interval_sec=0.5,
        )
        tap_timestamps = []
        executor.tap_mission.side_effect = lambda: tap_timestamps.append(clock.now)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=False),
        ])

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        stats = bot.run()

        self.assertEqual(executor.tap_mission.call_count, 5)
        self.assertEqual(stats["mission_claims"], 1)
        self.assertEqual(len(tap_timestamps), 5)
        for earlier, later in zip(tap_timestamps, tap_timestamps[1:]):
            self.assertAlmostEqual(later - earlier, 0.5)

    def test_mission_taps_only_after_fever_finishes(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            mission_tap_count=5,
            mission_tap_interval_sec=0.5,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=True, fever_button_pos=(1031, 650)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_FEVER_ACTIVE, fever_ready=False),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=False),
        ])

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        observer.verify_fever_activated.return_value = True
        stats = bot.run()

        self.assertEqual(executor.tap_fever.call_count, 1)
        self.assertEqual(executor.tap_mission.call_count, 5)
        self.assertEqual(stats["fever_activations"], 1)
        self.assertEqual(stats["mission_claims"], 1)

    def test_overlapping_sell_and_fever_coalesces_into_single_five_taps_after_fever(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            bag_transition_timeout_sec=2.0,
            mission_tap_count=5,
            mission_tap_interval_sec=0.5,
        )
        events = []
        executor.clear_bag.side_effect = lambda _obs=None: events.append("clear_bag")
        executor.tap_fever.side_effect = lambda _obs=None: events.append("tap_fever")
        executor.tap_mission.side_effect = lambda: events.append("tap_mission")

        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_RESTING, fever_ready=True, is_resting=True, fever_button_pos=(1031, 650)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=True, is_resting=False, fever_button_pos=(1031, 650)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_FEVER_ACTIVE, fever_ready=False),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=False),
        ])

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        observer.verify_fever_activated.return_value = True
        stats = bot.run()

        self.assertEqual(
            events,
            ["clear_bag", "tap_fever", "tap_mission", "tap_mission", "tap_mission", "tap_mission", "tap_mission"],
        )
        self.assertEqual(stats["bag_clears"], 1)
        self.assertEqual(stats["fever_activations"], 1)
        self.assertEqual(stats["fever_rest_skips"], 1)
        self.assertEqual(stats["mission_claims"], 1)

    def test_auto_upgrade_performs_upgrades_until_red_cost_then_closes(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            bag_transition_timeout_sec=2.0,
            upgrade_effect_timeout_sec=2.0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True, upgrade_button_pos=(66, 456)),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"first_upgrade_red_cost": False}),
            MinigameObservation(screen_state=MinigameScreenState.UNKNOWN),  # brief effect transition
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"first_upgrade_red_cost": False}),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"first_upgrade_red_cost": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=False),
        ])
        observer.card_changed.return_value = True

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.open_upgrade.assert_called_once()
        executor.tap_first_upgrade.assert_called_once()
        executor.close_upgrade.assert_called_once()
        self.assertEqual(stats["upgrades_completed"], 1)
        self.assertEqual(stats["status"], "stopped")

    def test_auto_upgrade_closes_when_card_unchanged_after_tap(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            bag_transition_timeout_sec=2.0,
            upgrade_effect_timeout_sec=1.0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observer.card_changed.return_value = False
        step = 0

        def next_obs():
            nonlocal step
            step += 1
            if step <= 5:
                return MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"first_upgrade_red_cost": False})
            bot.set_user_action("stop")
            return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.tap_first_upgrade.assert_called_once()
        executor.close_upgrade.assert_called_once()
        self.assertEqual(stats["upgrades_completed"], 0)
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
