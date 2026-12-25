"""Public HTTPS client for EAB gear extraction.

No SSH, paramiko, client certificates, or administrator credentials.
Uses certifi root CAs, Windows DPAPI + CNG P-256 key, PoW auto-registration,
and RFC 9421 request signing.
"""
import ctypes as c
from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import ssl
import threading
from urllib.parse import urlparse

import certifi

DEFAULT_BASE_URL = "https://gear.dpadpa.com"
MAX_CATALOG_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_CHALLENGE_BYTES = 4096
MAX_REGISTER_BYTES = 4096


def base_url():
    return os.environ.get("EAB_GEAR_API_URL", DEFAULT_BASE_URL).rstrip("/")


def folder():
    return Path(os.environ["LOCALAPPDATA"]) / "EAB/gear/device"


class Blob(c.Structure):
    _fields_ = [("size", c.c_uint32), ("data", c.c_void_p)]


def user_secret(data, *, protect=False):
    """Windows DPAPI, current user only, no UI."""
    buf = c.create_string_buffer(data)
    source = Blob(len(data), c.addressof(buf))
    target = Blob()
    api = c.WinDLL("crypt32", use_last_error=True)
    fn = api.CryptProtectData if protect else api.CryptUnprotectData
    if not fn(c.byref(source), None, None, None, None, 1, c.byref(target)):
        raise c.WinError(c.get_last_error())
    try:
        return c.string_at(target.data, target.size)
    finally:
        c.memset(target.data, 0, target.size)
        c.windll.kernel32.LocalFree(c.c_void_p(target.data))


@dataclass(frozen=True)
class DeviceCredentials:
    device_id: str
    signing_key: str
    public_key: str


class RegistrationError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _open_connection(url, timeout=20):
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        raise ValueError("invalid API URL")
    if parsed.scheme == "https":
        ctx = ssl.create_default_context(cafile=certifi.where())
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return http.client.HTTPSConnection(host, parsed.port or 443, context=ctx, timeout=timeout), parsed.path or ""
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost"):
        return http.client.HTTPConnection(host, parsed.port or 80, timeout=timeout), parsed.path or ""
    raise ValueError("HTTPS required for gear API")


def _request_json(method, path, body=None, headers=None, timeout=15, limit=MAX_CHALLENGE_BYTES):
    conn, prefix = _open_connection(base_url(), timeout=timeout)
    try:
        req_headers = dict(headers or {})
        if body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, prefix + path, body, req_headers)
        res = conn.getresponse()
        data = res.read(limit + 1)
        if len(data) > limit:
            raise OSError("response too large")
        return res.status, dict(res.getheaders()), data
    finally:
        conn.close()


_register_lock = threading.Lock()


def ensure_registered(cancelled=None, on_status=None):
    """Return active DeviceCredentials, auto-registering via PoW on first use."""
    from . import gear_enrollment as enrollment

    with _register_lock:
        try:
            saved = enrollment.load_registration()
        except Exception:
            saved = None
        if saved is not None:
            return DeviceCredentials(
                device_id=saved["device"],
                signing_key=saved["key"],
                public_key=saved["public_key"],
            )

        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("cancelled")
        if on_status is not None:
            on_status("registering")

        try:
            status, _, raw_ch = _request_json("GET", "/v1/challenge", timeout=12, limit=MAX_CHALLENGE_BYTES)
        except (OSError, http.client.HTTPException, ValueError):
            raise RegistrationError("server") from None
        if status == 429:
            raise RegistrationError("limit")
        if status != 200:
            raise RegistrationError("server")
        try:
            ch = json.loads(raw_ch)
            token = ch["token"]
            seed = ch["seed"]
            difficulty = ch["difficulty"]
        except (ValueError, KeyError, TypeError):
            raise RegistrationError("server") from None

        try:
            nonce = enrollment.solve_pow(seed, difficulty, cancelled=cancelled)
        except InterruptedError:
            raise
        except Exception:
            raise RegistrationError("setup") from None

        key_name = enrollment.new_key_name()
        key = None
        try:
            key = enrollment.SigningKey(key_name, create=True)
            pub_b64 = enrollment.b64(enrollment.public(key.public_key()))
            proof_payload = enrollment.encode({
                "nonce": nonce,
                "public_key": pub_b64,
                "token": token,
            })
            proof_b64 = enrollment.b64(key.sign(proof_payload))
            reg_body = enrollment.encode({
                "token": token,
                "nonce": nonce,
                "public_key": pub_b64,
                "proof": proof_b64,
            })
            status, _, raw_reg = _request_json(
                "POST", "/v1/register", body=reg_body, timeout=15, limit=MAX_REGISTER_BYTES,
            )
            if status == 503:
                raise RegistrationError("register_limit")
            if status == 429:
                raise RegistrationError("limit")
            if status == 403:
                raise RegistrationError("setup")
            if status != 200:
                raise RegistrationError("server")
            reg = json.loads(raw_reg)
            device_id = reg["device"]
            enrollment.save_registration(device_id, key_name, pub_b64)
            return DeviceCredentials(device_id=device_id, signing_key=key_name, public_key=pub_b64)
        except RegistrationError:
            if key is not None:
                try:
                    key.delete()
                except Exception:
                    pass
            raise
        except Exception:
            if key is not None:
                try:
                    key.delete()
                except Exception:
                    pass
            raise RegistrationError("server") from None
        finally:
            if key is not None:
                key.close()


def post_gear(creds, body, cancelled):
    """Send a signed POST /v1/gear request and return (status, headers, raw_body)."""
    from .gear_signing import headers as signed_headers

    if cancelled.is_set():
        raise InterruptedError("cancelled")
    req_headers = signed_headers(creds, "/v1/gear", body)
    conn, prefix = _open_connection(base_url(), timeout=30)
    try:
        if cancelled.is_set():
            raise InterruptedError("cancelled")
        conn.request("POST", prefix + "/v1/gear", bytes(body), req_headers)
        res = conn.getresponse()
        raw_headers = {k.lower(): v for k, v in res.getheaders()}
        data = res.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise OSError("response too large")
        return res.status, raw_headers, data
    finally:
        conn.close()


def fetch_catalog(etag=None, timeout=8):
    """Fetch /v1/catalog with optional ETag. Returns (status, new_etag, data_or_none)."""
    req_headers = {}
    if etag:
        req_headers["If-None-Match"] = etag
    conn, prefix = _open_connection(base_url(), timeout=timeout)
    try:
        conn.request("GET", prefix + "/v1/catalog", headers=req_headers)
        res = conn.getresponse()
        new_etag = res.getheader("ETag")
        if res.status == 304:
            res.read()
            return 304, new_etag or etag, None
        data = res.read(MAX_CATALOG_BYTES + 1)
        if len(data) > MAX_CATALOG_BYTES:
            raise OSError("catalog too large")
        return res.status, new_etag, data
    finally:
        conn.close()
