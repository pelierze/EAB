import unittest
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np

from src.chaos.bot import PartyRecruitmentBot
from src.chaos.exploration import NodeProgressionBot
from src.image_matcher import read_image

ROOT = Path(__file__).resolve().parents[1]


class ExplorationViewportTests(unittest.TestCase):
    def setUp(self):
        self.device = Mock(backend_name="Win32 (STOVE)")
        observer = Mock(heroes=[{}] * 4, config={"poll_seconds": 0,
                         "hero_list_scroll": {"settle_seconds": 0}})
        self.bot = PartyRecruitmentBot(self.device, ROOT, ROOT, observer=observer)
        self.raw = np.full((720, 1280, 3), 40, np.uint8)
        self.raw[:7] = self.raw[-7:] = 0
        self.device.capture_frame.return_value = self.raw

    def test_recruitment_input_and_reset(self):
        self.raw[7:713, 12:1268] = 100
        self.assertTrue((self.bot._capture() == 100).all())
        self.bot._tap((938, 628, 300, 64))
        self.device.tap.assert_called_once_with(1080, 654, delay=0)
        self.bot._scroll_hero_list(reverse=True)
        self.device.swipe.assert_called_once_with(650, 335, 1160, 335, duration=350, delay=0)
        self.raw[:] = 40
        self.assertIs(self.bot._capture(), self.raw)
        self.bot._tap((938, 628, 300, 64))
        self.device.tap.assert_called_with(1088, 660, delay=0)

    def test_ignore_adb_asymmetric_or_black_frames(self):
        self.device.backend_name = "ADB (Emulator)"
        self.assertIs(self.bot._capture(), self.raw)
        self.device.backend_name = "Win32 (STOVE)"
        self.raw[0] = 70
        self.assertIs(self.bot._capture(), self.raw)
        self.raw[:] = 0
        self.assertIs(self.bot._capture(), self.raw)

    def test_scaled_node_recognized_and_click_translated(self):
        screen = read_image(str(ROOT / "images/chaos/node_progression/raw/battle_detail_live.png"))
        self.raw[7:713, 12:1268] = cv2.resize(screen, (1256, 706))
        bot = NodeProgressionBot(self.device, ROOT, ROOT)
        normalized = bot._capture()
        self.assertEqual(bot._classify(normalized), "battle_detail")
        bounds = bot.observer.find(normalized, "enter_node")
        self.assertIsNotNone(bounds)
        bot._tap(bounds)
        x, y = self.device.tap.call_args.args
        self.assertAlmostEqual(x, 1080, delta=3)
        self.assertAlmostEqual(y, 654, delta=3)
