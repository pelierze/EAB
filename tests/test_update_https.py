import io
import ssl
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import call, patch

import certifi

from src.app_updater import download
from src.release_checker import DEFAULT_RELEASE_API_URL, check_updates, fetch_latest_release
from src.update_https import open_update_url


def verification_error(code):
    error = ssl.SSLCertVerificationError("verification failed")
    error.verify_code = code
    return urllib.error.URLError(error)


@patch("urllib.request.urlopen")
class UpdateHTTPSTest(unittest.TestCase):
    def test_system_success_never_loads_secondary_bundle(self, urlopen):
        request = urllib.request.Request(DEFAULT_RELEASE_API_URL)
        with patch("certifi.where", side_effect=AssertionError):
            self.assertIs(open_update_url(request, timeout=5), urlopen.return_value)
        urlopen.assert_called_once_with(request, timeout=5)

    def test_chain_failure_rechecks_release_with_verified_context(self, urlopen):
        for code in (2, 10, 20):
            with self.subTest(code=code):
                urlopen.reset_mock()
                response = io.BytesIO(b'{"tag_name":"v1.8.5"}')
                response.status = 200
                urlopen.side_effect = [verification_error(code), response]
                with patch("ssl.create_default_context", wraps=ssl.create_default_context) as create:
                    self.assertEqual(fetch_latest_release().version, "v1.8.5")
                create.assert_called_once_with(cafile=certifi.where())
                self.assertEqual(urlopen.call_count, 2)
                context = urlopen.call_args.kwargs["context"]
                self.assertTrue(context.check_hostname)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(context.get_ca_certs())

    def test_download_fallback_preserves_bytes_and_timeout(self, urlopen):
        for suffix in (".zip", ".zip.sha256.txt"):
            url = "https://github.com/pelierze/EAB/releases/download/v1.8.5/EAB-v1.8.5" + suffix
            response = io.BytesIO(b"test")
            response.headers = {"Content-Length": "4"}
            urlopen.side_effect = [verification_error(20), response]
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "payload"
                download(url, target, 4)
                self.assertEqual(target.read_bytes(), b"test")
                self.assertEqual(urlopen.call_args.kwargs["timeout"], 30)

    def test_other_failures_and_unrelated_requests_do_not_switch_trust(self, urlopen):
        for url, code in ((DEFAULT_RELEASE_API_URL + "-other", 10), (DEFAULT_RELEASE_API_URL, 62),
                          (DEFAULT_RELEASE_API_URL, 18), ("https://example.org/releases", 20),
                          ("https://api.github.com/repos/other/repo/releases/latest", 2)):
            with self.subTest(url=url, code=code):
                urlopen.reset_mock()
                urlopen.side_effect = verification_error(code)
                with self.assertRaises(urllib.error.URLError):
                    open_update_url(urllib.request.Request(url), timeout=5)
                urlopen.assert_called_once()

    def test_post_does_not_switch_trust(self, urlopen):
        urlopen.side_effect = verification_error(10)
        with self.assertRaises(urllib.error.URLError):
            open_update_url(urllib.request.Request(DEFAULT_RELEASE_API_URL, method="POST"), timeout=5)
        urlopen.assert_called_once()

    def test_expired_chain_stays_blocked_and_logged(self, urlopen):
        urlopen.side_effect = verification_error(10)
        with patch("src.release_checker.time.sleep") as sleep, self.assertLogs("e7.diagnostics.updater") as logs:
            stable, preview = check_updates("1.9.2")
        self.assertTrue(stable.failed and preview.failed)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)] * 2)
        self.assertEqual(urlopen.call_count, 12)
        for expected in ("code=10", "v1.9.2", "3/3", "프리릴리즈", "재검증 연결 실패"):
            self.assertIn(expected, str(logs.output))

    def test_expiry_recovers_after_delay(self, urlopen):
        response = io.BytesIO(b'{"tag_name":"v1.9.3"}')
        response.status = 200
        urlopen.side_effect = [verification_error(10), verification_error(10), response]
        with patch("src.release_checker.time.sleep") as sleep, patch(
                "src.release_checker.fetch_latest_prerelease", return_value=None):
            stable, _ = check_updates("1.9.2")
        sleep.assert_called_once_with(1)
        self.assertEqual(stable.update.version, "v1.9.3")

    def test_second_failure_propagates(self, urlopen):
        urlopen.side_effect = [verification_error(2), verification_error(10)]
        with self.assertRaises(urllib.error.URLError) as failure:
            fetch_latest_release()
        self.assertEqual(failure.exception.reason.verify_code, 10)
        self.assertEqual(urlopen.call_count, 2)
