"""EAB's restricted RFC 9421 profile. The CNG private key stays in Windows."""
from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from http_message_signatures import HTTPMessageSigner, algorithms


def sign(path, body, key, public_der, *, created=None, nonce=None):
    if path != "/v1/gear":
        raise ValueError("unexpected endpoint")
    signer = HTTPMessageSigner(signature_algorithm=algorithms.ECDSA_P256_SHA256)
    message = SimpleNamespace(method="POST", url="https://localhost" + path, headers={})
    created = created or datetime.now(timezone.utc)
    prepared = signer.prepare(
        message,
        key_id=hashlib.sha256(public_der).hexdigest(),
        label="eab",
        tag="eab-v1",
        nonce=nonce or secrets.token_hex(16),
        created=created,
        expires=created + timedelta(seconds=60),
        covered_component_ids=("@method", "@path"),
        body=bytes(body),
    )
    r, s = decode_dss_signature(key.sign(prepared.signature_base))
    signer.apply(message, prepared, r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return message.headers


def headers(creds, path, body):
    from .gear_enrollment import SigningKey, public

    try:
        with SigningKey(creds.signing_key) as key:
            result = sign(path, body, key, public(key.public_key()))
    except Exception:
        raise ValueError("request signing unavailable") from None
    out = {"Content-Type": "application/octet-stream", **result}
    device_id = getattr(creds, "device_id", None)
    if device_id:
        out["X-EAB-Device"] = device_id
    return out
