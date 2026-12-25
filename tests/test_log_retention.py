import logging
import os
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from src import log_retention
from src.chaos.exploration import ExplorationBot
from src.gui import SecretShopGUI
from src.failure_report import _recent_log
from src.log_retention import cleanup_logs


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'logs'
        self.session = self.root / 'session_1'
        self.session.mkdir(parents=True)

    def record(self, folder, name, index=0):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b'abc')
        stamp = time.time() - 3600 + index
        os.utime(folder, (stamp, stamp))
        return folder

    def test_limits_and_manual_cleanup(self):
        for i in range(35):
            self.record(self.root / 'report' / f'20261212_120000_{i:06}_세션_1_abcd0123', 'recent.log', i)
            self.record(self.session / 'unknown_events' / f'20261212_120000_{i}', '01_choices.png', i)
            self.record(self.session / f'image_test_20261212_120000_{i:08}', 'template.PNG', i)
            self.record(self.session / f'chaos_recruitment_{i:08}' / 'debug', 'recognition.jsonl', i)
        legacy = self.record(self.session / 'chaos_recruitment_abcdefgh', '01_observed.png')
        for name in ('bot.log', 'bot.log.1', 'settings.json'):
            (self.root / name).write_bytes(b'abc')
        cleanup_logs(self.root)
        self.assertFalse(legacy.exists())
        self.assertEqual(len(list(self.root.rglob('recent.log'))), 10)
        self.assertEqual(len(list(self.root.rglob('01_choices.png'))), 30)
        self.assertEqual(len(list(self.root.rglob('template.PNG'))), 5)
        self.assertEqual(len(list(self.root.rglob('recognition.jsonl'))), 10)
        self.assertTrue((self.session / 'image_test_20261212_120000_00000034').exists())
        result = cleanup_logs(self.root, clear=True)
        self.assertEqual(result.files, 56)
        self.assertEqual(result.bytes_removed, 168)
        self.assertTrue((self.root / 'bot.log').exists())
        self.assertTrue((self.root / 'settings.json').exists())
        self.assertEqual(cleanup_logs(self.root, clear=True).files, 0)

    def test_unknown_attachments_links_and_recent_legacy(self):
        legacy = self.record(self.session / 'chaos_recruitment_12345678', '02_before_input.png')
        (legacy / 'my-notes.txt').write_text('mine')
        os.utime(legacy, None)
        other = self.record(self.session / 'chaos_recruitment_mine', 'current.png')
        cleanup_logs(self.root)
        self.assertTrue((legacy / '02_before_input.png').exists())
        original = log_retention._ordinary
        with patch('src.log_retention._ordinary', side_effect=lambda p, directory=True: p != legacy and original(p, directory)):
            cleanup_logs(self.root, clear=True)
        self.assertTrue((legacy / '02_before_input.png').exists())
        cleanup_logs(self.root, clear=True)
        self.assertTrue((legacy / 'my-notes.txt').exists())
        self.assertTrue((other / 'current.png').exists())

    def test_evidence_expiry_and_recruitment_share(self):
        bot = ExplorationBot(Mock(), Path(__file__).parents[1], self.session)
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        bot.recruitment.adb.capture_frame.return_value = frame
        with patch('src.chaos.debug.time.monotonic', return_value=0) as clock:
            bot.recruitment._capture()
            bot.recruitment._record('before_input')
            history = bot.nodes.diagnostic_history
            self.assertEqual(len(history.transitions), 1)
            clock.return_value = 179
            history.remember(frame)
            self.assertEqual(len(history.recent), 2)
            clock.return_value = 180
            self.assertEqual(history.export(self.root / 'export')['frames'], 1)
            self.assertFalse(list(self.session.rglob('*.png')))
            bot.recruitment.adb.screenshot.assert_not_called()

    def test_debug_rounds_are_bounded(self):
        with patch('src.chaos.exploration.NodeProgressionBot'), patch('src.chaos.exploration.PartyRecruitmentBot') as recruit:
            recruit.return_value.stop_event.is_set.return_value = False
            bot = ExplorationBot(Mock(), Path(__file__).parents[1], self.session, debug_mode=True, target_clears=11)
            bot._run_stages = Mock(return_value={'status': 'round_cleared'})
            self.assertEqual(bot.run()['cleared_rounds'], 11)
        self.assertEqual(len(list(self.session.rglob('recognition.jsonl'))), 10)

    def test_manual_confirmation_and_busy_guard(self):
        app = object.__new__(SecretShopGUI)
        app.root = Mock()
        app.is_closing = app.update_in_progress = app._cleanup_running = False
        session = SimpleNamespace(is_running=True, bot_thread=None)
        app.sessions = [session]
        with patch('src.gui.messagebox') as dialog, patch('src.gui.threading.Thread') as thread, \
                patch('src.gui.log_root', return_value=self.root):
            app._cleanup_logs(manual=True)
            dialog.askyesno.assert_not_called()
            session.is_running = False
            dialog.askyesno.return_value = False
            app._cleanup_logs(manual=True)
            thread.assert_not_called()
            dialog.askyesno.return_value = True
            app._cleanup_logs(manual=True)
            app._cleanup_logs(manual=True)
            thread.assert_called_once()
            thread.call_args.kwargs['target']()
            _, finish, result = app.root.after.call_args.args
            finish(result)
            self.assertFalse(app._cleanup_running)

    def test_rotation(self):
        system = self.root / 'system'
        system.mkdir()
        (system / 'bot.log').write_bytes(b'old\n' * 1400000 + b'last entry\n')
        app = object.__new__(SecretShopGUI)
        app.sessions = []
        root_logger = logging.Logger('isolated')
        with patch('src.gui.log_root', return_value=self.root), \
                patch('src.gui.logging.getLogger', return_value=root_logger):
            app._setup_logging()
        handler = root_logger.handlers[0]
        self.addCleanup(handler.close)
        self.assertLessEqual((system / 'bot.log').stat().st_size, 5 * 1024**2)
        self.assertTrue(any(b'last entry' in p.read_bytes() for p in system.glob('bot.log*')))
        self.assertEqual(handler.maxBytes, 5 * 1024**2)
        self.assertEqual(handler.backupCount, 3)
        handler.maxBytes = 128
        for _ in range(8):
            root_logger.info('x' * 90)
        self.assertEqual(len(list(system.glob('bot.log*'))), 4)

    def test_report_survives_log_rotation(self):
        (self.root / 'bot.log.1').write_bytes(b'previous action\n')
        (self.root / 'bot.log').write_bytes(b'failure\n')
        self.assertEqual(_recent_log(self.root / 'bot.log'), 'previous action\nfailure')
