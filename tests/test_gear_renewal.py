import tempfile
import time
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from src import gear_access as access


class RenewalTests(unittest.TestCase):
    def test_renewal_window(self):
        day = access.DAY
        cert = dict(issued=0, expires=90*day)
        for when in (59, 60, 89):
            self.assertEqual(access.renewal_due(cert, when*day), when >= 60)
        for when in (90, 140):
            with self.assertRaises(PermissionError):
                access.renewal_due(cert, when*day)
        self.assertTrue(access.renewal_due(dict(issued=0, expires=120*day), 60*day))

    def test_retry_delay_and_denial(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(access, "folder", return_value=home/"device"))
        (home/"enrollment-v1").mkdir()
        ctx = Mock()
        self.enterContext(patch.object(access, "_active", return_value=(
            home, {}, dict(issued=0, expires=int(time.time())+3600), ctx)))
        self.enterContext(patch.object(access, "_serial", return_value="A1"))
        rotate = self.enterContext(patch.object(access, "_rotate", side_effect=OSError))
        self.assertIs(access.prepare(), ctx)
        self.assertIs(access.prepare(), ctx)
        rotate.assert_called_once()
        first = access._read_local(home/"retry.dpapi")
        self.assertEqual(first["attempts"], 1)
        with patch.object(time, "time", return_value=first["after"]):
            self.assertIs(access.prepare(), ctx)
        second = access._read_local(home/"retry.dpapi")
        self.assertEqual(second["attempts"], 2)
        self.assertGreaterEqual(second["after"]-first["after"], 120)
        rotate.side_effect = PermissionError()
        with patch.object(time, "time", return_value=second["after"]), self.assertRaises(ValueError):
            access.prepare()
