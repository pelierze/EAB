"""Public test cases use synthetic files only. The release gate runs on the private builder."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from gear_private import check_release as gate


class ReleaseBoundary(unittest.TestCase):
    def test_packaged_gear_tab_must_match_requested_build(self):
        pin = "a" * 64
        with patch.object(gate, "CArchiveReader") as reader:
            archive = reader.return_value
            archive.toc = {"PYZ.pyz": (0, "z")}
            pyz = archive.open_embedded_archive.return_value
            pyz.toc = dict.fromkeys(("gear_approval_pin", "src.gui", "src.gear_enrollment",
                                     "src.gear_access", "src.gear_signing", "src.gear_export",
                                     "src.gear_format", "src.gear_catalog", "src.gear_catalog_sync",
                                     "tools.gear_pktmon", "tools.gear_session"))
            def extract(module, raw=False):
                return b"" if raw else compile(sources[module], module, "exec")

            pyz.extract.side_effect = extract
            for enabled in (False, True):
                sources = {"gear_approval_pin": f"PIN = {pin!r}\nENABLE_GEAR_TAB = {enabled}",
                           "src.gui": "from gear_approval_pin import ENABLE_GEAR_TAB"}
                gate.inspect_exe(Path("EAB.exe"), pin, enabled)
                with self.assertRaises(ValueError):
                    gate.inspect_exe(Path("EAB.exe"), pin, not enabled)
            del pyz.toc["tools.gear_session"]
            with self.assertRaises(ValueError):
                gate.inspect_exe(Path("EAB.exe"), pin, True)
            pyz.toc["tools.gear_session"] = None
            sources["src.gui"] = "ENABLE_GEAR_TAB = False"
            with self.assertRaises(ValueError):
                gate.inspect_exe(Path("EAB.exe"), pin, True)

    def test_private_paths_and_material(self):
        for name in ("tools.gear_offline", "GEAR_PRIVATE.ops", "tools/gear_verify.py",
                     ".ssh/config", "gears/export.json", "profile.pcapng", "client.key",
                     "unrelated.cer", "trial.dpapi", "signed.csr", "../outside", "my-account.json"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                gate.inspect_blob(name, b"fake")
        for data in (b"-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAAAAA",
                     b"-----BEGIN CERTIFICATE-----\nAAAAAAAA", b"Host oci1\n IdentityFile example",
                     b'{"account_id":1}', b"SQLite format 3\0", b"EAB1\0test"):
            with self.assertRaises(ValueError):
                gate.inspect_blob("_internal/update_config.json", data)

    def test_certifi_only(self):
        with self.assertRaises(ValueError):
            gate.inspect_blob("_internal/certifi/cacert.pem", b"other CA")
        gate.inspect_blob("_internal/certifi/cacert.pem", Path(gate.certifi.where()).read_bytes())

    def test_embedded_decoder_and_wrong_pin(self):
        with patch.object(gate, "CArchiveReader") as reader:
            archive = reader.return_value
            archive.toc = {"PYZ.pyz": (0, "z")}
            pyz = archive.open_embedded_archive.return_value
            pyz.toc = {"tools.gear_offline": ()}
            with self.assertRaises(ValueError):
                gate.inspect_exe(Path("EAB-Updater.exe"), "a"*64)
            pyz.toc = {"gear_approval_pin": ()}
            pyz.extract.return_value.co_consts = ("b"*64, None)
            with self.assertRaises(ValueError):
                gate.inspect_exe(Path("EAB.exe"), "a"*64)

    def test_rehashed_zip_must_match_checked_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            build = folder/"candidate"
            (build/"_internal").mkdir(parents=True)
            files = {"EAB.exe": b"app", "EAB-Updater.exe": b"updater", "_internal/python312.dll": b"lib"}
            for name, data in files.items():
                (build/name).write_bytes(data)
            archive = folder/"EAB-v1.8.9.zip"
            for change in ({}, {"_internal/client.key": b"fake"}, {"EAB-Updater.exe": b"other"}):
                with zipfile.ZipFile(archive, "w") as z:
                    for name, data in (files | change).items():
                        z.writestr(archive.stem+"/"+name, data)
                checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
                archive.with_suffix(".zip.sha256.txt").write_text(checksum+"  "+archive.name)
                if not change:
                    gate.verify_update(build, archive)
                else:
                    with self.assertRaises(ValueError):
                        gate.verify_update(build, archive)
