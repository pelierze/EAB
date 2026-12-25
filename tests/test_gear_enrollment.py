import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from src import gear_enrollment as e


class EnrollmentTests(unittest.TestCase):
    def test_pow_solve_and_cancel(self):
        nonce = e.solve_pow("abc123", 8)
        self.assertTrue(e.pow_valid("abc123", nonce, 8))
        self.assertFalse(e.pow_valid("other", nonce, 8))
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            e.solve_pow("abc123", 20, cancelled=cancel)

    @unittest.skipUnless(os.name == "nt", "Windows CNG + DPAPI")
    def test_save_load_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            self.assertIsNone(e.load_registration())
            name = e.new_key_name()
            device_id = "eab-" + "1" * 32
            with e.SigningKey(name, create=True) as key:
                pub_b64 = e.b64(e.public(key.public_key()))
            e.save_registration(device_id, name, pub_b64)
            loaded = e.load_registration()
            self.assertEqual(loaded, {"device": device_id, "key": name, "public_key": pub_b64})
            self.assertTrue(e.reset_registration())
            self.assertIsNone(e.load_registration())
            self.assertFalse(e.reset_registration())
            # Key must be deleted in CNG too.
            with self.assertRaises(OSError):
                e.SigningKey(name)

    @unittest.skipUnless(os.name == "nt", "Windows ACL")
    def test_hardlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            root = e.registration_store(create=True)
            state_path = root / "state.dpapi"
            state_path.write_bytes(b"x")
            alias = root.parent / "link"
            os.link(state_path, alias)
            with self.assertRaises(ValueError):
                e.registration_store(create=False)
            alias.unlink()
