import logging
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.runtime_diagnostics import diagnostic_logger, diagnostic_path, update_failure_hint


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.local = tempfile.TemporaryDirectory()
        self.addCleanup(self.local.cleanup)
        self.enterContext(patch('src.log_paths.installation', return_value=Path(self.local.name) / '.e7-update-test'))

    def test_update_log_survives_internal_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            internal = root / '_internal'
            internal.mkdir()
            logger = logging.Logger('app')
            with patch('src.runtime_diagnostics.logging.getLogger', return_value=logger), \
                    patch('src.log_paths.installation', return_value=root):
                diagnostic_logger('updater')
            try:
                logger.info('before')
                internal.rename(root / 'backup')
                internal.mkdir()
                logger.info('after')
                path = root / 'logs/update/updater.log'
                self.assertEqual(Path(diagnostic_path(logger)), path)
                self.assertIn(str(path), update_failure_hint(logger))
                for marker in ('before', 'after'):
                    self.assertIn(marker, path.read_text(encoding='utf-8'))
            finally:
                for handler in logger.handlers:
                    handler.close()

    def test_unwritable_installation_reports_actual_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'logs').touch()
            logger = logging.Logger('fallback')
            with patch('src.runtime_diagnostics.logging.getLogger', return_value=logger), \
                    patch.dict(os.environ, {'LOCALAPPDATA': directory}):
                diagnostic_logger('updater', install_root=root)
            try:
                self.assertIn(str(root / 'EAB/logs/update/updater.log'), update_failure_hint(logger))
            finally:
                for handler in logger.handlers:
                    handler.close()

    def test_failure_evidence_survives_staging_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {'LOCALAPPDATA': directory}):
                logger = diagnostic_logger('test-persistent')
            try:
                with tempfile.TemporaryDirectory(dir=directory) as staging:
                    try:
                        raise PermissionError(13, 'execution denied', str(Path(staging) / 'app.exe'))
                    except PermissionError:
                        logger.exception('Update launch failed')
                evidence = Path(diagnostic_path(logger)).read_text(encoding='utf-8')
                self.assertIn('PermissionError', evidence)
                self.assertIn('execution denied', evidence)
                self.assertIn('Traceback', evidence)
                self.assertEqual(Path(diagnostic_path(logger)).parent,
                                 Path(directory) / 'EAB/logs/system')
            finally:
                for handler in logger.handlers[:]:
                    handler.close()
                    logger.removeHandler(handler)

    def test_old_logs_stay_intact_and_fallback_uses_eab(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / 'SecretShopBot-E7/logs/test-fallback.log'
            legacy.parent.mkdir(parents=True)
            legacy.write_bytes(b'previous run')
            (root / 'EAB/logs/system').mkdir(parents=True)
            (root / 'EAB/logs/system/test-fallback.log').mkdir()
            fallback = root / 'temp'
            with patch.dict(os.environ, {'LOCALAPPDATA': directory}), \
                    patch('tempfile.gettempdir', return_value=str(fallback)):
                logger = diagnostic_logger('test-fallback')
            try:
                logger.info('new run')
                path = fallback / 'EAB/logs/system/test-fallback.log'
                self.assertEqual(Path(diagnostic_path(logger)), path)
                self.assertIn('new run', path.read_text(encoding='utf-8'))
                self.assertEqual(legacy.read_bytes(), b'previous run')
            finally:
                for handler in logger.handlers[:]:
                    handler.close()
                    logger.removeHandler(handler)

    def test_unwritable_log_locations_do_not_prevent_execution(self):
        with patch('pathlib.Path.mkdir', side_effect=PermissionError('denied')):
            logger = diagnostic_logger('test-unwritable')
        try:
            self.assertIsInstance(logger.handlers[0], logging.NullHandler)
            self.assertIn('캡처', update_failure_hint(logger))
            logger.info('Application may still start')
        finally:
            logger.handlers.clear()
