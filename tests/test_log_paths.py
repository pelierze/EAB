import logging
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.gui import SecretShopGUI, log_session
from src.log_paths import log_root, migrate_logs
from src.log_retention import cleanup_logs
from src.failure_report import save_failure_report


class LogLayoutTest(unittest.TestCase):
    def setUp(self):
        self.install = Path(self.enterContext(tempfile.TemporaryDirectory())) / '설치'
        self.root = self.install / 'logs'
        self.local = self.install.parent / 'local'
        self.enterContext(patch('src.log_paths.user_bases', return_value=[self.local]))

    def put(self, path, value='old'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def test_legacy_files_and_conflicts(self):
        self.put(self.install / '_internal/logs/bot.log')
        self.put(self.install / '_internal/logs/session_1/chaos_recruitment_12345678/debug/recognition.jsonl')
        self.put(self.install / '_internal/logs/report/abc/screen.png')
        self.put(self.install / 'update_logs/updater.log')
        self.put(self.root / 'system/bot.log', 'new')
        self.put(self.install / 'gears/diagnostics/EAB-gear-error-20261225-120000-123456.json')
        self.put(self.install / 'gears/my.json')
        shared = self.local / 'SecretShopBot-E7/logs/startup.log'
        self.put(shared)
        for _ in range(2):
            migrate_logs(self.install, self.root)
        self.assertEqual((self.root / 'system/bot.log').read_text(), 'new')
        self.assertEqual([p.read_text() for p in (self.root / 'system').glob('bot.log.previous-*')], ['old'])
        self.assertFalse((self.install / '_internal/logs').exists())
        self.assertTrue((self.root / 'report/abc/screen.png').exists())
        self.assertTrue((self.root / 'exploration/session_1/chaos_recruitment_12345678/debug/recognition.jsonl').exists())
        self.assertTrue((self.root / 'update/updater.log').exists())
        self.assertTrue((self.root / 'gear/EAB-gear-error-20261225-120000-123456.json').exists())
        self.assertTrue((self.install / 'gears/my.json').exists())
        self.assertTrue(shared.exists())
        self.assertTrue((self.root / 'legacy/SecretShopBot-E7/startup.log').exists())

    def test_unwritable_install(self):
        self.put(self.root)
        self.assertEqual(log_root(self.install), self.local / 'EAB/logs')

    def test_cleanup_limits_and_protected_files(self):
        folder = self.root / 'exploration/session_1'
        self.put(folder / 'bot.log')
        self.put(folder / 'bot.log.1')
        self.put(folder / 'notes.txt')
        self.put(self.root / 'update/updater.log')
        self.put(self.root / 'update/updater.log.1')
        for i in range(32):
            path = self.root / f'gear/EAB-gear-error-20261225-120000-{i:06}.json'
            self.put(path)
            # Automatic cleanup skips files being written at the cutoff.
            os.utime(path, (1700000000 + i, 1700000000 + i))
        self.put(self.root / 'gear/mine.json')
        cleanup_logs(self.root)
        self.assertEqual(len(list((self.root / 'gear').glob('EAB-*.json'))), 30)
        cleanup_logs(self.root, clear=True)
        self.assertFalse(list(self.root.rglob('*.log.1')))
        self.assertTrue((folder / 'bot.log').exists())
        self.assertTrue((folder / 'notes.txt').exists())
        self.assertTrue((self.root / 'update/updater.log').exists())
        self.assertTrue((self.root / 'gear/mine.json').exists())

    def test_session_and_module_isolation_in_report(self):
        self.root.mkdir(parents=True)
        app = object.__new__(SecretShopGUI)
        app.sessions = [SimpleNamespace(name=str(i), session_id=f'session_{i}', _ui_initialized=False)
                        for i in (1, 2)]
        log = logging.Logger('isolated')
        with patch('src.gui.log_root', return_value=self.root), patch('src.gui.logging.getLogger', return_value=log):
            app._setup_logging()
        for handler in log.handlers:
            self.addCleanup(handler.close)
        log.info('system-only')
        for mode, session in [('shop','1'), ('chaos','1'), ('chaos','2'), ('event','1'), ('penguin','1')]:
            with log_session(session, mode):
                log.info('%s-%s', mode, session)
        self.assertIn('system-only', (self.root / 'system/bot.log').read_text(encoding='utf8'))
        path = self.root / 'exploration/session_1/bot.log'
        report = save_failure_report(self.root, path, {}, None, '1', 'chaos')
        self.assertEqual(report.parent, self.root / 'report')
        recent = (report / 'recent.log').read_text(encoding='utf8')
        self.assertIn('chaos-1', recent)
        for other in ('chaos-2', 'shop-1', 'system-only', 'event-1', 'penguin-1'):
            self.assertNotIn(other, recent)
        self.assertEqual(len(list(self.root.rglob('bot.log'))), 6)
