"""Version 1 invitation exchange. No network, CA or administrator configuration."""
import base64
import ctypes as c
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, utils
from cryptography.hazmat.primitives.serialization.ssh import SSHCertificateType

from .gear_access import folder, user_secret

try:
    from gear_approval_pin import PIN
except ImportError:
    PIN = None  # Unprovisioned builds cannot enroll.

PROFILE = "cng-software-dpapi-v1"
VERSION = 1


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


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
        raise ValueError("invalid enrollment")


def verified(package, kind, pin=None):
    pin = pin or PIN
    require(pin and package["kind"] == kind and package["version"] == VERSION)
    body = dict(package)
    signature = raw(body.pop("signature"))
    ed25519.Ed25519PublicKey.from_public_bytes(bytes.fromhex(pin)).verify(signature, encode(body))
    require(body["issued"] <= time.time() < body["expires"])
    return body


class SigningKey:
    """Current-user persisted CNG P-256 key. Never request private material."""
    def __init__(self, name, create=False):
        require(re.fullmatch("EAB-gear-[0-9a-f]{32}", name))
        self.api = c.WinDLL("ncrypt")
        self.provider = c.c_void_p()
        self.key = c.c_void_p()
        self.check(self.api.NCryptOpenStorageProvider(c.byref(self.provider),
                                                      "Microsoft Software Key Storage Provider", 0))
        try:
            if create:
                self.check(self.api.NCryptCreatePersistedKey(self.provider, c.byref(self.key),
                                                             "ECDSA_P256", name, 0, 0))
                self.check(self.api.NCryptFinalizeKey(self.key, 0))
            else:
                self.check(self.api.NCryptOpenKey(self.provider, c.byref(self.key), name, 0, 0x40))
            policy, size = c.c_ulong(), c.c_ulong()
            self.check(self.api.NCryptGetProperty(self.key, "Export Policy", c.byref(policy),
                                                   4, c.byref(size), 0))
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
        self.check(self.api.NCryptExportKey(self.key, None, "ECCPUBLICBLOB", None,
                                             buf, 72, c.byref(size), 0))
        require(size.value == 72 and buf.raw[:4] == b"ECS1")
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b"\x04"+buf.raw[8:])

    def sign(self, data):
        buf, size = c.create_string_buffer(64), c.c_ulong()
        self.check(self.api.NCryptSignHash(self.key, None, hashlib.sha256(data).digest(), 32,
                                            buf, 64, c.byref(size), 0x40))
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


def store(create=False):
    import win32api
    import win32file
    import win32security as sec
    root = folder().parent / "enrollment-v1"
    check_path(root)
    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    sid = sec.GetTokenInformation(token, sec.TokenUser)[0]
    if create and not root.exists():
        root.parent.mkdir(parents=True, exist_ok=True)
        attr = sec.SECURITY_ATTRIBUTES()
        attr.SECURITY_DESCRIPTOR = sec.ConvertStringSecurityDescriptorToSecurityDescriptor(
            "D:P(A;OICI;FA;;;" + sec.ConvertSidToStringSid(sid) + ")", 1)
        win32file.CreateDirectory(str(root), attr)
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
        # Windows rename refuses any existing destination.
        require(os.name == "nt")
        tmp.rename(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_package(path):
    check_path(path)
    require(path.stat().st_size <= 65536)
    return json.loads(path.read_bytes())


def keys(request):
    ssh = ser.load_ssh_public_key(request["ssh"].encode())
    csr = x509.load_pem_x509_csr(request["csr"].encode())
    signer = ser.load_der_public_key(raw(request["signer"]))
    require(isinstance(ssh, ed25519.Ed25519PublicKey) and csr.is_signature_valid
            and isinstance(csr.public_key(), ec.EllipticCurvePublicKey)
            and isinstance(csr.public_key().curve, ec.SECP256R1)
            and isinstance(signer, ec.EllipticCurvePublicKey)
            and isinstance(signer.curve, ec.SECP256R1) and signer != csr.public_key())
    require(ssh.public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH).decode() == request["ssh"]
            and not csr.extensions and csr.public_bytes(ser.Encoding.PEM).decode() == request["csr"]
            and csr.subject == x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, request["invite"])]))
    return ssh, csr.public_key(), signer


def fingerprints(request):
    return [hashlib.sha256(public(key)).hexdigest() for key in keys(request)]


def verify_request(request):
    require(re.fullmatch("[0-9a-f]{48}", request["invite"]))
    require(request["profile"] == PROFILE and request["version"] == VERSION)
    ssh, tls, signer = keys(request)
    body = dict(request)
    proofs = body.pop("proofs")
    data = encode(body)
    ssh.verify(raw(proofs[0]), data)
    for key, proof in zip((tls, signer), proofs[1:], strict=True):
        key.verify(raw(proof), data, ec.ECDSA(hashes.SHA256()))
    return digest(fingerprints(request))


def pending():
    root = store()
    state = json.loads(user_secret((root / "request.dpapi").read_bytes()))
    require(state["home"] == str(root))
    request = state["request"]
    verify_request(request)
    ssh, tls, signer = keys(request)
    with SigningKey(state["key"]) as key:
        require(key.public_key() == signer)
    require(ser.load_ssh_private_key(raw(state["identity"]), None).public_key() == ssh)
    if not (root / "client.key").exists():
        save_new(root / "client.key", raw(state["encrypted"]))
    require(ser.load_pem_private_key((root / "client.key").read_bytes(),
                                     raw(state["password"])).public_key() == tls)
    return state


def begin(invite):
    body = verified(invite, "invite")
    require(re.fullmatch("[0-9a-f]{48}", body["id"]))
    require(body["profile"] == PROFILE and body["expires"] - body["issued"] <= 86400)
    import paramiko
    root = store(True)
    if (root / "request.dpapi").exists():
        state = pending()
        require(state["request"]["invite"] == body["id"])
        return state["request"]
    ssh = ed25519.Ed25519PrivateKey.generate()
    identity = ssh.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.OpenSSH, ser.NoEncryption())
    require(paramiko.Ed25519Key.from_private_key(io.StringIO(identity.decode())).can_sign())
    tls = ec.generate_private_key(ec.SECP256R1())
    csr = x509.CertificateSigningRequestBuilder().subject_name(
        x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, body["id"])]))
    password = secrets.token_hex(32).encode()
    name = "EAB-gear-" + secrets.token_hex(16)
    with SigningKey(name, True) as key:
        try:
            request = dict(version=VERSION, profile=PROFILE, invite=body["id"],
                           ssh=ssh.public_key().public_bytes(ser.Encoding.OpenSSH,
                                                             ser.PublicFormat.OpenSSH).decode(),
                           csr=csr.sign(tls, hashes.SHA256()).public_bytes(ser.Encoding.PEM).decode(),
                           signer=b64(public(key.public_key())))
            data = encode(request)
            request["proofs"] = [b64(ssh.sign(data)), b64(tls.sign(data, ec.ECDSA(hashes.SHA256()))),
                                 b64(key.sign(data))]
            verify_request(request)
            state = dict(home=str(root), request=request, password=b64(password), key=name,
                         encrypted=b64(tls.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8,
                                                         ser.BestAvailableEncryption(password))),
                         identity=b64(identity))
            save_new(root / "request.dpapi", user_secret(encode(state), protect=True))
        except Exception:
            key.delete()
            raise
    save_new(root / "client.key", raw(state["encrypted"]))
    return request


def validate_approval(package, request, pin=None):
    body = verified(package, "approval", pin)
    require(body["request"] == digest(request) and body["keys"] == fingerprints(request)
            and re.fullmatch("gear-[a-f0-9]{32}", body["device"]))
    ssh, tls, _ = keys(request)
    cert = x509.load_pem_x509_certificate(body["client"].encode())
    identity = ser.load_ssh_public_identity(body["certificate"].encode())
    identity.verify_cert_signature()
    require(identity.type == SSHCertificateType.USER and identity.public_key() == ssh
            and identity.valid_principals == [body["device"].encode()]
            and cert.public_key() == tls and identity.valid_after <= time.time()
            and cert.not_valid_before_utc.timestamp() <= time.time()
            and body["expires"] <= min(identity.valid_before, cert.not_valid_after_utc.timestamp()))
    require(isinstance(ser.load_ssh_public_key(body["host"].encode()), ed25519.Ed25519PublicKey))
    server = x509.load_pem_x509_certificate(body["server"].encode())
    require(server.not_valid_before_utc.timestamp() <= time.time() < server.not_valid_after_utc.timestamp())
    return body


def install(package):
    state = pending()
    validate_approval(package, state["request"])
    root = store()
    for name, data in [("client.pem", package["client"].encode()), ("approval.json", encode(package))]:
        path = root / name
        if path.exists():
            require(path.read_bytes() == data)
        else:
            save_new(path, data)


def credentials():
    root = store()
    state = pending()
    body = validate_approval(read_package(root / "approval.json"), state["request"])
    require((root / "client.pem").read_bytes() == body["client"].encode())
    return root, state, body
