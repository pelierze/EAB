import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519
from src import gear_enrollment as e


@unittest.skipUnless(os.name == "nt", "Windows registration")
class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=home))
        self.authority = ed25519.Ed25519PrivateKey.generate()
        self.enterContext(patch.object(e, "PIN", self.authority.public_key().public_bytes_raw().hex()))
        self.invite = self.make_invitation()

    def make_invitation(self, seconds=3600):
        now = int(time.time())
        body = dict(id=secrets.token_hex(24), kind="invite", version=1,
                    issued=now, expires=now+seconds, profile=e.PROFILE)
        return dict(body, signature=e.b64(self.authority.sign(e.encode(body))))

    def tearDown(self):
        file = e.folder().parent / "enrollment-v1" / "request.dpapi"
        if file.exists():
            with e.SigningKey(json.loads(e.user_secret(file.read_bytes()))["key"]) as key:
                key.delete()

    def test_expired_forged_and_unpinned(self):
        with self.assertRaises(ValueError):
            e.begin(self.make_invitation(-1))
        with self.assertRaises(InvalidSignature):
            e.begin(dict(self.invite, id="edited"))
        with patch.object(e, "PIN", None), self.assertRaises(ValueError):
            e.begin(self.invite)
        self.assertFalse(e.folder().parent.exists())

    def test_unavailable(self):
        with patch.object(e, "SigningKey", side_effect=OSError), self.assertRaises(OSError):
            e.begin(self.invite)
        self.assertEqual(list(e.store().iterdir()), [])

    def test_resume_and_key_protection(self):
        original = e.save_new
        def interrupted(path, data):
            if path.name == "client.key":
                raise OSError()
            original(path, data)
        with patch.object(e, "save_new", interrupted), self.assertRaises(OSError):
            e.begin(self.invite)
        request = e.begin(self.invite)
        self.assertEqual(request, e.begin(self.invite))
        self.assertEqual(len(e.verify_request(request)), 64)
        root = e.store()
        self.assertTrue((root / "client.key").read_bytes().startswith(b"-----BEGIN ENCRYPTED"))
        for file in root.iterdir():
            self.assertNotIn(b"BEGIN OPENSSH PRIVATE KEY", file.read_bytes())
        with self.assertRaises(ValueError):
            e.begin(self.make_invitation())
        with self.assertRaises(FileExistsError):
            e.save_new(root / "client.key", b"wrong")

    def test_copied_folder_and_hardlink(self):
        e.begin(self.invite)
        root = e.store()
        other = root.parent / "copy"
        shutil.copytree(root, other / "EAB/gear/enrollment-v1")
        with patch.dict(os.environ, LOCALAPPDATA=str(other)), self.assertRaises(ValueError):
            e.pending()
        alias = root.parent / "link"
        os.link(root / "client.key", alias)
        with self.assertRaises(ValueError):
            e.store()
        alias.unlink()

    def test_ownership_proofs(self):
        request = e.begin(self.invite)
        with self.assertRaises(ValueError):
            e.verify_request(dict(request, invite="other"))
        with self.assertRaises(InvalidSignature):
            e.verify_request(dict(request, proofs=[e.b64(bytes(64)), *request["proofs"][1:]]))
