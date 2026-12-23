import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from src import gear_access as access
from src import gear_catalog_sync as cat_sync
from src import gear_enrollment as enrollment
from src import gear_export as gear


class PublicAccessTests(unittest.TestCase):
    def test_https_enforced_for_remote_urls(self):
        with self.assertRaises(ValueError):
            access._open_connection("http://gear.dpadpa.com")
        conn, prefix = access._open_connection("http://127.0.0.1:19443")
        conn.close()
        self.assertEqual(prefix, "")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_dpapi_tamper(self):
        secret = os.urandom(32)
        protected = access.user_secret(secret, protect=True)
        self.assertNotIn(secret, protected)
        self.assertEqual(access.user_secret(protected), secret)
        with self.assertRaises(OSError):
            access.user_secret(protected[:-1] + bytes([protected[-1] ^ 1]))

    @unittest.skipUnless(os.name == "nt", "Windows CNG + DPAPI")
    def test_auto_registration_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            def fake_json(method, path, body=None, headers=None, timeout=15, limit=4096):
                if path == "/v1/challenge":
                    return 200, {}, json.dumps({
                        "token": "a" * 32,
                        "seed": "feedbeef",
                        "difficulty": 6,
                        "expires": 9999999999,
                    }).encode()
                if path == "/v1/register":
                    payload = json.loads(body)
                    self.assertTrue(enrollment.pow_valid("feedbeef", payload["nonce"], 6))
                    return 200, {}, json.dumps({"device": "eab-" + "b" * 32, "status": "active"}).encode()
                raise AssertionError(path)

            statuses = []
            with patch.object(access, "_request_json", side_effect=fake_json):
                creds = access.ensure_registered(on_status=statuses.append)
                self.assertEqual(statuses, ["registering"])
                self.assertEqual(creds.device_id, "eab-" + "b" * 32)
                # Second call reuses saved credentials without network.
                statuses.clear()
                creds2 = access.ensure_registered(on_status=statuses.append)
                self.assertEqual(statuses, [])
                self.assertEqual(creds2, creds)
            self.assertTrue(enrollment.reset_registration())
            self.assertIsNone(enrollment.load_registration())

    def test_cancel_before_post_gear(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            access.post_gear(None, b"EAB1\x02", cancel)

    def test_catalog_sync_validation_and_fallback(self):
        self.addCleanup(cat_sync.set_overlay, None)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            good = {
                "schema_version": 1,
                "heroes": {"c1001": {"en": "Ras", "ko": "라스"}},
                "gear": {"ecs99w": ["weapon", 88]},
                "sets": {"set_new": {"en": "NewSet", "ko": "신규"}},
            }
            with patch.object(access, "fetch_catalog", return_value=(200, '"v1"', json.dumps(good).encode())):
                self.assertTrue(cat_sync.refresh_catalog())
            self.assertEqual(cat_sync.get_overlay()["heroes"]["c1001"]["ko"], "라스")
            self.assertEqual(cat_sync.get_overlay()["gear"]["ecs99w"], ("weapon", 88))
            # 304 keeps cached overlay.
            with patch.object(access, "fetch_catalog", return_value=(304, '"v1"', None)):
                self.assertTrue(cat_sync.refresh_catalog())
            # Malformed response falls back safely to cached overlay.
            with patch.object(access, "fetch_catalog", return_value=(200, '"bad"', b'{"schema_version":99}')):
                self.assertFalse(cat_sync.refresh_catalog())
            self.assertEqual(cat_sync.get_overlay()["heroes"]["c1001"]["ko"], "라스")

    def test_registration_error_maps_to_incomplete(self):
        with patch.object(gear, "ensure_registered", side_effect=access.RegistrationError("register_limit")):
            with self.assertRaisesRegex(gear.Incomplete, "^register_limit$"):
                gear.credentials()
