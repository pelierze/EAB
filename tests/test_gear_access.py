import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from src import gear_access as access
from src import gear_export as gear


class UserAccessTests(unittest.TestCase):
    def test_only_installation_identity(self):
        with patch.dict(os.environ, LOCALAPPDATA="C:/Example User"):
            cmd = access.command()
            self.assertEqual(cmd[-1], "eabgear@oci1.dpadpa.com")
            self.assertEqual(cmd[cmd.index("-F")+1], "none")
            self.assertEqual(Path(cmd[cmd.index("-i")+1]), access.folder() / "identity")
            for item in ("IdentityAgent=none", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes",
                         "BatchMode=yes", "ClearAllForwardings=yes", "GlobalKnownHostsFile=none"):
                self.assertIn(item, cmd)
            self.assertNotIn("oci1", cmd)
            self.assertFalse(any(a in cmd for a in ("-L","-R","-D","-W")))
            self.assertTrue(any(a.startswith("CertificateFile=") and "identity-cert.pub" in a for a in cmd))

    def test_no_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            old = access.folder().parent
            old.mkdir(parents=True)
            for file in ("client.key","client.pem","server-public.pem"):
                (old/file).touch()
            with patch.object(access.ssl, "create_default_context") as tls:
                with self.assertRaisesRegex(gear.Incomplete, "setup"):
                    gear.credentials()
                tls.assert_not_called()

    def test_cancel_before_connection(self):
        cancel = threading.Event()
        cancel.set()
        with patch.object(access.subprocess, "Popen") as ssh, self.assertRaises(InterruptedError):
            with access.tunnel(cancel, None):
                self.fail()
        ssh.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_dpapi_tamper(self):
        secret = os.urandom(32)
        protected = access.user_secret(secret, protect=True)
        self.assertNotIn(secret, protected)
        self.assertEqual(access.user_secret(protected), secret)
        with self.assertRaises(OSError):
            access.user_secret(protected[:-1]+bytes([protected[-1] ^ 1]))

    @unittest.skipUnless(os.name == "nt", "Windows registration")
    def test_incomplete_registration_never_uses_pilot(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            root = access.folder().parent
            (root / "enrollment-v1").mkdir(parents=True)
            access.folder().mkdir()
            with patch.object(access.ssl, "create_default_context") as tls, \
                    patch.object(access.subprocess, "Popen") as ssh, \
                    self.assertRaisesRegex(gear.Incomplete, "setup"):
                gear.credentials()
            tls.assert_not_called()
            ssh.assert_not_called()

    def test_managed_host_pin_before_auth(self):
        import paramiko
        from unittest.mock import Mock
        ctx = Mock(installation=(Mock(), Mock()))
        with patch.object(access.socket, "create_connection"), patch.object(paramiko, "Transport") as client, \
                patch.object(access.subprocess, "Popen") as legacy, self.assertRaises(OSError):
            with access.tunnel(threading.Event(), ctx):
                self.fail()
        client.return_value.__enter__.return_value.auth_publickey.assert_not_called()
        legacy.assert_not_called()
