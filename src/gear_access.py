"""Installation-only access. No user SSH configuration or administrator identity."""
import ctypes as c
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import socket
import ssl
import subprocess
import threading
import json
import time
import secrets

HOST = "oci1.dpadpa.com"
ACCOUNT = "eabgear"
SSH = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/OpenSSH/ssh.exe"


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


DAY = 86400
_renew_lock = threading.Lock()


def renewal_due(package, now):
    if now >= package["expires"]:
        raise PermissionError("expired")
    return now >= package["issued"] + 60*DAY or package["expires"] - now <= 30*DAY


def _write_local(path, data):
    from . import gear_enrollment as e
    import tempfile
    e.check_path(path)
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(f.name)
    try:
        with f:
            f.write(user_secret(e.encode(data), protect=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read_local(path):
    if not path.exists():
        return {}
    return json.loads(user_secret(path.read_bytes()))


def _serial(package):
    from cryptography import x509
    return format(x509.load_pem_x509_certificate(package["client"].encode()).serial_number, "X")


def _context(root, state, package, cert, overlap=None):
    from .gear_enrollment import raw
    import io
    import paramiko
    if package.get("next_server"):
        package = dict(package)
        staged = package.pop("next_server")
        if time.time() >= package["switch_at"]:
            overlap = package["server"] if time.time() < package["switch_at"]+DAY else None
            package["server"] = staged
        else:
            overlap = staged
    ctx = ssl.create_default_context(cadata=package["server"])
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, root / "client.key", password=raw(state["password"]))
    key = paramiko.Ed25519Key.from_private_key(io.StringIO(raw(state["identity"]).decode()))
    key.load_certificate(package["certificate"])
    host = paramiko.hostkeys.HostKeyEntry.from_line(HOST + " " + package["host"])
    if not host or not host.key:
        raise ValueError("host key")
    ctx.installation = key, host.key
    ctx.signing_key = state["key"]
    ctx.expires = package["expires"]
    # Same-subject self-signed certificates need separate OpenSSL trust stores.
    if overlap and overlap != package["server"]:
        ctx.previous = _context(root, state, dict(package, server=overlap), cert)
    return ctx


def _active():
    from . import gear_enrollment as e
    root = e.store()
    local = _read_local(root / "rotation.dpapi")
    if not local:
        root, state, package = e.credentials()
        cert = root / "client.pem"
    else:
        state = e.pending()
        package = local["package"]
        e.validate_approval(package, state["request"])
        cert = root / ("client-"+_serial(package)+".pem")
        e.require(cert.read_bytes() == package["client"].encode())
    overlap = local.get("previous_server") if local.get("until", 0) > time.time() else None
    return root, state, package, _context(root, state, package, cert, overlap)


def _exchange(ctx, data):
    import http.client
    from . import gear_enrollment as e
    with tunnel(threading.Event(), ctx) as tls:
        conn = http.client.HTTPSConnection("127.0.0.1", context=ctx, timeout=25)
        conn.sock = tls
        try:
            from .gear_signing import headers
            body = e.encode(data)
            conn.request("POST", "/v1/renew", body, headers(ctx, "/v1/renew", body))
            response = conn.getresponse()
            if response.status in (401, 403):
                raise PermissionError("not authorized")
            if response.status != 200:
                raise OSError("renewal offline")
            return json.loads(response.read(65537))
        finally:
            conn.close()


def _rotate(root, state, old, ctx, exchange):
    from . import gear_enrollment as e
    serial = _serial(old)
    generation = old.get("generation", 1)
    message = dict(action="renew", device=old["device"], serial=serial, generation=generation,
                   original=state["request"])
    with e.SigningKey(state["key"]) as key:
        message["signature"] = e.b64(key.sign(e.encode(message)))
    staged = root / "candidate.dpapi"
    saved = _read_local(staged)
    if saved.get("previous") == serial:
        reply = dict(status="ready", package=saved, id=saved["ticket"])
    else:
        reply = exchange(ctx, message)
        if reply["status"] == "pending":
            return None
    new = reply["package"]
    e.validate_approval(new, state["request"])
    e.require(reply["status"] == "ready" and new["device"] == old["device"]
              and new["generation"] == generation+1 and new["previous"] == serial
              and new["ticket"] == reply["id"] and _serial(new) != serial)
    cert = root / ("client-"+_serial(new)+".pem")
    if not cert.exists():
        e.save_new(cert, new["client"].encode())
    e.require(cert.read_bytes() == new["client"].encode())
    candidate = _context(root, state, new, cert, old["server"])
    # Recover after a lost probe acknowledgement even when the old serial has retired.
    if not saved or saved.get("previous") != serial:
        _write_local(staged, new)
    probe = exchange(candidate, dict(action="probe", id=new["ticket"]))
    e.require(probe == dict(status="verified", id=new["ticket"]))
    _write_local(root / "rotation.dpapi", dict(package=new, previous_server=old["server"],
                                              until=min(old["expires"], int(time.time())+DAY)))
    staged.unlink(missing_ok=True)
    return candidate


def prepare(exchange=_exchange):
    """Check before capture, and in a background task when the tab is initialized."""
    if not os.path.lexists(folder().parent / "enrollment-v1"):
        return tls_context()
    with _renew_lock:
        try:
            root, state, package, ctx = _active()
            now = int(time.time())
            if not renewal_due(package, now):
                return ctx
            retry_path = root / "retry.dpapi"
            retry = _read_local(retry_path)
            if retry.get("serial") != _serial(package):
                retry = {}
            if retry.get("after", 0) > now:
                return ctx
            try:
                candidate = _rotate(root, state, package, ctx, exchange)
                if candidate is not None:
                    return candidate
            except PermissionError:
                raise
            except Exception:
                # An invalid or unreachable candidate must never replace the working credential.
                pass
            attempts = min(10, retry.get("attempts", 0)+1)
            wait = min(21600, 60*2**(attempts-1))
            _write_local(retry_path, dict(serial=_serial(package), attempts=attempts,
                                         after=now+wait+secrets.randbelow(wait//4)))
            renewal_due(package, time.time())
            return ctx
        except Exception:
            raise ValueError("registration or recovery required") from None


def tls_context():
    if os.path.lexists(folder().parent / "enrollment-v1"):
        try:
            return _active()[3]
        except Exception:
            raise ValueError("registration required") from None

    from .gear_enrollment import check_path
    home = folder()
    for name in ("identity", "identity-cert.pub", "known_hosts", "client.key", "client.pem",
                 "server-public.pem", "unlock.dpapi"):
        check_path(home / name)
        if not (home / name).is_file():
            raise FileNotFoundError(name)
    ctx = ssl.create_default_context(cafile=home / "server-public.pem")
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(home / "client.pem", home / "client.key",
                        password=user_secret((home / "unlock.dpapi").read_bytes()))
    return ctx


def command():
    home = folder()
    return [str(SSH), "-F", "none", "-T", "-o", "BatchMode=yes",
            "-o", "IdentityAgent=none", "-o", "IdentitiesOnly=yes",
            "-o", "PreferredAuthentications=publickey", "-o", "StrictHostKeyChecking=yes",
            "-o", "GlobalKnownHostsFile=none", "-o", "UpdateHostKeys=no",
            "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10",
            "-o", 'UserKnownHostsFile="' + (home / "known_hosts").as_posix() + '"',
            "-o", 'CertificateFile="' + (home / "identity-cert.pub").as_posix() + '"',
            "-i", str(home / "identity"), ACCOUNT + "@" + HOST]


def _pump(peer, proc, upload):
    try:
        if upload:
            while data := peer.recv(65536):
                proc.stdin.write(data)
                proc.stdin.flush()
        else:
            while data := proc.stdout.read1(65536):
                peer.sendall(data)
    except (OSError, ValueError):
        pass
    finally:
        if upload:
            try:
                proc.stdin.close()
            except OSError:
                pass
        else:
            try:
                peer.shutdown(socket.SHUT_WR)
            except OSError:
                pass


@contextmanager
def managed_stream(ctx):
    # No ssh-agent, OpenSSH config, key discovery or plaintext key file.
    import paramiko
    key, host = ctx.installation
    try:
        with socket.create_connection((HOST, 22), timeout=10) as sock, paramiko.Transport(sock) as client:
            client.get_security_options().key_types = (host.get_name(),)
            client.start_client(timeout=10)
            if client.get_remote_server_key() != host:
                raise OSError("host key mismatch")
            client.auth_timeout = 10
            client.auth_publickey(ACCOUNT, key)
            if not client.is_authenticated():
                raise OSError("authentication failed")
            with client.open_session(timeout=10) as channel:
                channel.settimeout(30)
                channel.invoke_shell()
                local, peer = socket.socketpair()
                with local, peer:
                    def relay(reader, writer):
                        try:
                            while data := reader.recv(65536):
                                writer.sendall(data)
                        except (OSError, EOFError):
                            pass
                        finally:
                            try:
                                writer.shutdown(socket.SHUT_WR)
                            except (OSError, EOFError):
                                pass
                    threads = [threading.Thread(target=relay, args=pair, daemon=True)
                               for pair in ((peer, channel), (channel, peer))]
                    for thread in threads:
                        thread.start()
                    try:
                        local.settimeout(25)
                        with ctx.wrap_socket(local, server_hostname="127.0.0.1") as tls:
                            yield tls
                    finally:
                        channel.close()
                        peer.close()
                        for thread in threads:
                            thread.join(2)
    except paramiko.SSHException:
        raise OSError("installation tunnel unavailable") from None


@contextmanager
def tunnel(cancelled, ctx):
    """The account accepts only a single stdio stream to the local TLS gateway."""
    if cancelled.is_set():
        raise InterruptedError()
    if getattr(ctx, "installation", None):
        with ExitStack() as stack:
            try:
                tls = stack.enter_context(managed_stream(ctx))
            except ssl.SSLCertVerificationError:
                if not getattr(ctx, "previous", None):
                    raise
                tls = stack.enter_context(managed_stream(ctx.previous))
            # Never retry a request once the caller has started sending it.
            yield tls
        return
    local, peer = socket.socketpair()
    with local, peer, subprocess.Popen(command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        threads = [threading.Thread(target=_pump, args=(peer, proc, direction), daemon=True)
                   for direction in (True, False)]
        try:
            for thread in threads:
                thread.start()
            local.settimeout(25)
            with ctx.wrap_socket(local, server_hostname="127.0.0.1") as tls:
                yield tls
        finally:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)
            for thread in threads:
                if thread.ident:
                    thread.join(2)
