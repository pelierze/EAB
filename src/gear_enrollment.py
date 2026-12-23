"""Public-mode device key management and PoW helper.

Uses a current-user persisted Windows CNG ECDSA P-256 key (non-exportable)
and DPAPI-protected local metadata. No administrator CA or invitation files.
"""
import base64
import ctypes as c
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec, utils

from .gear_access import folder, user_secret

DEVICE_RE = re.compile(r"^eab-[0-9a-f]{32}$")
NONCE_RE = re.compile(r"^[0-9A-Za-z._-]{1,64}$")
KEY_NAME_RE = re.compile(r"^EAB-gear-[0-9a-f]{32}$")
REGISTRATION_DIR_NAME = "registration-v2"


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def b64(data):
    return base64.b64encode(data).decode("ascii")


def raw(value):
    return base64.b64decode(value, validate=True)


def public(key):
    return key.public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)


def require(ok):
    if not ok:
        raise ValueError("invalid registration")


def pow_valid(seed, nonce, difficulty):
    if not isinstance(seed, str) or not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        return False
    if type(difficulty) is not int or not 1 <= difficulty <= 32:
        return False
    h = hashlib.sha256(f"{seed}:{nonce}".encode("ascii")).digest()
    return (int.from_bytes(h, "big") >> (256 - difficulty)) == 0


def solve_pow(seed, difficulty, cancelled=None, *, max_iterations=1 << 28):
    """Find an ASCII hex nonce so SHA-256(f'{seed}:{nonce}') has >= difficulty leading zero bits."""
    if not isinstance(seed, str) or not seed.isascii():
        raise ValueError("invalid pow seed")
    if type(difficulty) is not int or not 1 <= difficulty <= 28:
        raise ValueError("unsupported pow difficulty")
    prefix = (seed + ":").encode("ascii")
    shift = 256 - difficulty
    for counter in range(max_iterations):
        if cancelled is not None and (counter & 4095) == 0 and cancelled.is_set():
            raise InterruptedError("cancelled")
        nonce = format(counter, "x")
        h = hashlib.sha256(prefix + nonce.encode("ascii")).digest()
        if (int.from_bytes(h, "big") >> shift) == 0:
            return nonce
    raise RuntimeError("pow exhausted")


class SigningKey:
    """Current-user persisted CNG P-256 key. Never request private material."""

    def __init__(self, name, create=False):
        require(bool(KEY_NAME_RE.fullmatch(name)))
        self.api = c.WinDLL("ncrypt")
        self.provider = c.c_void_p()
        self.key = c.c_void_p()
        self.check(self.api.NCryptOpenStorageProvider(
            c.byref(self.provider), "Microsoft Software Key Storage Provider", 0))
        try:
            if create:
                self.check(self.api.NCryptCreatePersistedKey(
                    self.provider, c.byref(self.key), "ECDSA_P256", name, 0, 0))
                self.check(self.api.NCryptFinalizeKey(self.key, 0))
            else:
                self.check(self.api.NCryptOpenKey(self.provider, c.byref(self.key), name, 0, 0x40))
            policy, size = c.c_ulong(), c.c_ulong()
            self.check(self.api.NCryptGetProperty(
                self.key, "Export Policy", c.byref(policy), 4, c.byref(size), 0))
            require(policy.value == 0 and size.value == 4)
        except Exception:
            self.close()
            raise

    @staticmethod
    def check(status):
        if status:
            raise OSError("CNG key unavailable")

    def public_key(self):
        buf, size = c.create_string_buffer(72), c.c_ulong()
        self.check(self.api.NCryptExportKey(
            self.key, None, "ECCPUBLICBLOB", None, buf, 72, c.byref(size), 0))
        require(size.value == 72 and buf.raw[:4] == b"ECS1")
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b"\x04" + buf.raw[8:])

    def sign(self, data):
        buf, size = c.create_string_buffer(64), c.c_ulong()
        self.check(self.api.NCryptSignHash(
            self.key, None, hashlib.sha256(data).digest(), 32, buf, 64, c.byref(size), 0x40))
        require(size.value == 64)
        return utils.encode_dss_signature(int.from_bytes(buf.raw[:32]), int.from_bytes(buf.raw[32:]))

    def delete(self):
        self.check(self.api.NCryptDeleteKey(self.key, 0))
        self.key = None

    def close(self):
        if self.key:
            self.api.NCryptFreeObject(self.key)
        self.api.NCryptFreeObject(self.provider)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def check_path(path):
    require(path.is_absolute() and not str(path).startswith("\\\\"))
    for node in (*reversed(path.parents), path):
        try:
            info = node.lstat()
        except FileNotFoundError:
            continue
        require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        if not stat.S_ISDIR(info.st_mode):
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)


def registration_store(create=False):
    root = folder().parent / REGISTRATION_DIR_NAME
    check_path(root)
    if os.name != "nt":
        if create:
            root.mkdir(parents=True, exist_ok=True)
        return root
    import win32api
    import win32file
    import win32security as sec
    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    sid = sec.GetTokenInformation(token, sec.TokenUser)[0]
    if create and not root.exists():
        root.parent.mkdir(parents=True, exist_ok=True)
        attr = sec.SECURITY_ATTRIBUTES()
        attr.SECURITY_DESCRIPTOR = sec.ConvertStringSecurityDescriptorToSecurityDescriptor(
            "D:P(A;OICI;FA;;;" + sec.ConvertSidToStringSid(sid) + ")", 1)
        win32file.CreateDirectory(str(root), attr)
    if root.exists():
        for item in [root, *root.iterdir()]:
            check_path(item)
            acl = sec.GetFileSecurity(str(item), sec.DACL_SECURITY_INFORMATION).GetSecurityDescriptorDacl()
            require(acl and acl.GetAceCount() == 1 and acl.GetAce(0)[2] == sid
                    and acl.GetAce(0)[0][0] == sec.ACCESS_ALLOWED_ACE_TYPE)
    return root


def save_new(path, data):
    check_path(path)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            tmp.rename(path)
        else:
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_state(root, data):
    path = root / "state.dpapi"
    check_path(path)
    stream = tempfile.NamedTemporaryFile(dir=root, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(user_secret(encode(data), protect=True))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def load_registration():
    """Return dict(device, key, public_key) if registered and usable, else None."""
    root = registration_store(create=False)
    state_path = root / "state.dpapi"
    if not state_path.exists():
        return None
    data = json.loads(user_secret(state_path.read_bytes()))
    require(isinstance(data, dict))
    device_id = data.get("device")
    key_name = data.get("key")
    pub_b64 = data.get("public_key")
    require(isinstance(device_id, str) and bool(DEVICE_RE.fullmatch(device_id)))
    require(isinstance(key_name, str) and bool(KEY_NAME_RE.fullmatch(key_name)))
    require(isinstance(pub_b64, str) and bool(pub_b64))
    with SigningKey(key_name) as key:
        require(b64(public(key.public_key())) == pub_b64)
    return {"device": device_id, "key": key_name, "public_key": pub_b64}


def save_registration(device_id, key_name, public_der_b64):
    require(bool(DEVICE_RE.fullmatch(device_id)))
    require(bool(KEY_NAME_RE.fullmatch(key_name)))
    root = registration_store(create=True)
    _write_state(root, {"device": device_id, "key": key_name, "public_key": public_der_b64})


def reset_registration():
    """Delete the local CNG signing key and DPAPI state so the next export re-registers."""
    root = folder().parent / REGISTRATION_DIR_NAME
    if not root.exists():
        return False
    key_name = None
    state_path = root / "state.dpapi"
    if state_path.exists():
        try:
            data = json.loads(user_secret(state_path.read_bytes()))
            if isinstance(data, dict) and isinstance(data.get("key"), str):
                key_name = data["key"]
        except Exception:
            pass
    if key_name and KEY_NAME_RE.fullmatch(key_name):
        try:
            with SigningKey(key_name) as key:
                key.delete()
        except Exception:
            pass
    shutil.rmtree(root, ignore_errors=False)
    return True


def new_key_name():
    return "EAB-gear-" + secrets.token_hex(16)
