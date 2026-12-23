import base64
from datetime import datetime, timezone
import os
import secrets
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from http_message_signatures import algorithms

from src import gear_signing as signing, gear_enrollment, gear_export


class FixtureKey:
    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.der = gear_enrollment.public(self.key.public_key())
        self.encoded = base64.b64encode(self.der).decode()

    def sign(self, data):
        self.base = data
        return self.key.sign(data, ec.ECDSA(hashes.SHA256()))

    def headers(self, body, path="/v1/gear", **kwargs):
        return signing.sign(path, body, self, self.der, **kwargs)


def wsgi(headers):
    return {"HTTP_"+name.upper().replace("-", "_"):value for name,value in headers.items()
            if name.lower() != "content-type"}


class SigningTests(unittest.TestCase):
    def test_rfc9421_b24(self):
        public = ser.load_der_public_key(base64.b64decode(
            "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEqIVYZVLCrPZHGHjP17CTW0/+D9Lf"
            "w0EkjqF7xB4FivAxzic30tMM4GF+hR6Dxh71Z50VGGdldkkDXZCnTNnoXQ=="))
        base = ('"@status": 200\n"content-type": application/json\n'
                '"content-digest": sha-512=:mEWXIS7MaLRuGgxOBdODa3xqM1XdEvxoYhvlCFJ4'
                '1QJgJc4GTsPp29l5oGX69wWdXymyU0rjJuahq4l5aGgfLQ==:\n"content-length": 23\n'
                '"@signature-params": ("@status" "content-type" "content-digest" "content-length");'
                'created=1618884473;keyid="test-key-ecc-p256"')
        signature = base64.b64decode("wNmSUAhwb5LxtOtOpNa6W5xj067m5hFrj0XQ4fvpaCLx0NK"
                                     "ocgPquLgyahnzDnDAUy5eCdlYUEkLIj+32oiasw==")
        algorithms.ECDSA_P256_SHA256(public_key=public).verify(signature=signature, message=base.encode())

    def test_profile(self):
        key = FixtureKey()
        headers = key.headers(b"hello", created=datetime.fromtimestamp(1700000000, timezone.utc),
                              nonce="ab"*16)
        self.assertEqual(headers["Content-Digest"],"sha-256=:LPJNul+wow4m6DsqxbninhsWHlwfp0JecwQzYpOLmCQ=:")
        self.assertIn(b'"@method": POST\n"@path": /v1/gear\n"content-digest": sha-256=:',key.base)
        self.assertIn('expires=1700000060',headers["Signature-Input"])
        self.assertNotEqual(key.headers(b"hello")["Signature-Input"],key.headers(b"hello")["Signature-Input"])

    @unittest.skipUnless(os.name=="nt","CNG")
    def test_windows_non_exportable(self):
        name = "EAB-gear-"+secrets.token_hex(16)
        with gear_enrollment.SigningKey(name, create=True) as key:
            try:
                headers = signing.headers(SimpleNamespace(signing_key=name, device_id="eab-" + "0" * 32), "/v1/gear", b"hello")
                self.assertIn("Signature", headers)
                self.assertEqual(headers["X-EAB-Device"], "eab-" + "0" * 32)
            finally:
                key.delete()

    def test_timeout_never_retries(self):
        from src import gear_access
        key = FixtureKey()
        with patch.object(gear_access, "base_url", return_value="https://gear.dpadpa.com"), \
                patch.object(signing, "headers", return_value=key.headers(b"hello")), \
                patch.object(gear_access.http.client, "HTTPSConnection") as mock:
            mock.return_value.getresponse.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                gear_access.post_gear(SimpleNamespace(signing_key="k", device_id="eab-" + "0" * 32), b"hello", threading.Event())
            mock.return_value.request.assert_called_once()
