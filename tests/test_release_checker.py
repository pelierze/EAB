import json
import ssl
import tempfile
import tkinter as tk
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, call, patch

from src.release_checker import (
    ChannelResult,
    ReleaseInfo,
    check_updates,
    fetch_latest_prerelease,
    get_available_prerelease,
    get_available_update,
    get_available_updates,
    is_newer_version,
    parse_version,
)


class ReleaseCheckerTest(unittest.TestCase):
    def test_parse_version_supports_v_prefix(self):
        self.assertEqual(parse_version("v1.2.3"), (1, 2, 3))
        self.assertEqual(parse_version("1.2.3-beta"), (1, 2, 3))
        self.assertEqual(parse_version("v1.3.0-rc.1"), (1, 3, 0))

    def test_is_newer_version_orders_prereleases_below_stable(self):
        self.assertTrue(is_newer_version("v1.8.0-alpha.1", "1.7.9"))
        self.assertTrue(is_newer_version("v1.8.0-beta.1", "v1.8.0-alpha.2"))
        self.assertTrue(is_newer_version("v1.8.0-beta.2", "v1.8.0-beta.1"))
        self.assertTrue(is_newer_version("v1.8.0-rc.1", "v1.8.0-beta.2"))
        self.assertTrue(is_newer_version("v1.8.0", "v1.8.0-rc.1"))
        self.assertFalse(is_newer_version("v1.8.0-rc.1", "1.8.0"))

    @patch("src.release_checker.fetch_latest_release")
    def test_get_available_update_returns_release_when_newer(self, mock_fetch):
        mock_fetch.return_value = ReleaseInfo(
            version="v1.2.0",
            url="https://example.com/release",
            name="v1.2.0",
        )

        release = get_available_update(current_version="1.1.3")

        self.assertIsNotNone(release)
        self.assertEqual(release.version, "v1.2.0")

    @patch("src.release_checker.fetch_latest_release")
    def test_get_available_update_returns_none_when_same_or_older(self, mock_fetch):
        mock_fetch.return_value = ReleaseInfo(
            version="1.1.3",
            url="https://example.com/release",
            name="1.1.3",
        )

        release = get_available_update(current_version="1.1.3")

        self.assertIsNone(release)

    def test_fetch_latest_prerelease_ignores_drafts_and_picks_newest(self):
        payload = [
            {"tag_name": "v1.9.0-alpha.1", "draft": True, "prerelease": True, "html_url": "https://example.com/draft"},
            {"tag_name": "v1.8.0", "draft": False, "prerelease": False, "html_url": "https://example.com/stable"},
            {"tag_name": "v1.8.1-beta.1", "draft": False, "prerelease": True, "html_url": "https://example.com/b1"},
            {"tag_name": "v1.8.1-rc.1", "draft": False, "prerelease": True, "html_url": "https://example.com/rc1"},
        ]
        response = Mock()
        response.status = 200
        response.read.return_value = json.dumps(payload).encode("utf-8")
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)

        with patch("urllib.request.urlopen", return_value=response):
            pre = fetch_latest_prerelease("https://example.com/releases")

        self.assertIsNotNone(pre)
        self.assertEqual(pre.version, "v1.8.1-rc.1")
        self.assertTrue(pre.prerelease)

    @patch("src.release_checker.fetch_latest_prerelease")
    @patch("src.release_checker.fetch_latest_release")
    def test_get_available_updates_separates_stable_and_newer_prerelease(self, mock_stable, mock_pre):
        mock_stable.return_value = ReleaseInfo("v1.8.0", "https://example.com/1.8.0", "v1.8.0")
        mock_pre.return_value = ReleaseInfo("v1.8.1-beta.1", "https://example.com/1.8.1b1", "v1.8.1-beta.1", prerelease=True)

        stable, pre = get_available_updates(current_version="1.7.9")
        self.assertIsNotNone(stable)
        self.assertEqual(stable.version, "v1.8.0")
        self.assertIsNotNone(pre)
        self.assertEqual(pre.version, "v1.8.1-beta.1")

        # Older prerelease (v1.8.0-rc.1) is suppressed when stable v1.8.0 exists
        mock_pre.return_value = ReleaseInfo("v1.8.0-rc.1", "https://example.com/1.8.0rc1", "v1.8.0-rc.1", prerelease=True)
        self.assertIsNone(get_available_prerelease(current_version="1.7.9", stable_release=mock_stable.return_value))


class UpdateCheckTest(unittest.TestCase):
    @patch("src.release_checker.time.sleep")
    @patch("src.release_checker.fetch_latest_prerelease", return_value=None)
    @patch("src.release_checker.fetch_latest_release")
    def test_transient_errors_recover(self, fetch, pre, sleep):
        latest = ReleaseInfo("v2.0.0", "", "")
        fetch.side_effect = [urllib.error.URLError(TimeoutError("timeout")),
                             urllib.error.HTTPError("url", 503, "busy", {}, None), latest]
        with self.assertLogs("src.release_checker", "INFO") as logs:
            stable, preview = check_updates("1.0.0")
        self.assertEqual(stable, ChannelResult(latest))
        self.assertEqual(preview, ChannelResult())
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])
        pre.assert_called_once()
        for expected in ("릴리즈 업데이트 확인 실패", "TimeoutError", "code=503", "재시도 성공", "3/3"):
            self.assertIn(expected, str(logs.output))

    @patch("src.release_checker.time.sleep")
    def test_failure_is_bounded_and_preserves_other_channel(self, sleep):
        latest = ReleaseInfo("v2.0.0", "", "")
        with patch("src.release_checker.fetch_latest_release", return_value=latest), \
                patch("src.release_checker.fetch_latest_prerelease", side_effect=ConnectionResetError) as pre, \
                self.assertLogs("src.release_checker", "WARNING") as logs:
            self.assertEqual(check_updates("1.0.0"), (ChannelResult(latest), ChannelResult(failed=True)))
        self.assertEqual(pre.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertIn("프리릴리즈 업데이트 확인 실패", logs.output[-1])
        self.assertIn("확인 종료", logs.output[-1])

    @patch("src.release_checker.time.sleep")
    def test_permanent_errors_do_not_retry(self, sleep):
        for error in (urllib.error.URLError(ssl.SSLCertVerificationError("issuer")),
                      urllib.error.HTTPError("url", 429, "limited", {}, None),
                      ValueError("invalid payload")):
            with self.subTest(error=error), patch("src.release_checker.fetch_latest_release", side_effect=error) as fetch, \
                    patch("src.release_checker.fetch_latest_prerelease", return_value=None), \
                    self.assertLogs("src.release_checker", "WARNING") as logs:
                self.assertEqual(check_updates(), (ChannelResult(failed=True), ChannelResult()))
                fetch.assert_called_once()
                self.assertIn("1/3", logs.output[0])
        sleep.assert_not_called()

    def test_manual_check_and_status(self):
        from src import i18n
        from src.gui import SecretShopGUI, SessionView

        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        with tempfile.TemporaryDirectory() as tmp, patch("src.gui.get_runtime_root", return_value=Path(tmp)), \
                patch.object(SessionView, "_session_settings_path", return_value=Path(tmp) / "settings.json"), \
                patch.object(SessionView, "_chaos_preset_path", return_value=Path(tmp) / "presets.json"), \
                patch.object(SecretShopGUI, "_setup_logging"), patch.object(SecretShopGUI, "_start_settings_update"), \
                patch("src.gui.threading.Thread") as worker, patch.object(SecretShopGUI, "_request_app_update") as prompt:
            app = SecretShopGUI(root)
            view = app.sessions[0]
            button = view.release_check_btn
            failed = ChannelResult(failed=True)
            ok = ChannelResult()
            self.assertTrue(button.instate(["disabled"]))
            app._apply_release_update(failed, failed)
            self.assertEqual(view.release_status_label["text"], i18n.tr("업데이트 확인 실패\n현재 버전은 계속 사용할 수 있습니다."))
            self.assertTrue(button.instate(["!disabled"]))
            self.assertEqual(button["text"], i18n.tr("다시 확인"))
            self.assertEqual(view.release_link_btn["text"], i18n.tr("최신 버전 다운로드"))
            with patch("src.gui.webbrowser.open") as browser:
                view.release_link_btn.invoke()
                browser.assert_called_once_with("https://github.com/pelierze/EAB/releases/latest")
            worker.reset_mock()
            button.invoke()
            self.assertEqual(view.release_link_btn.winfo_manager(), "")
            button.invoke()
            app._start_release_check()
            worker.assert_called_once_with(target=app._load_release_update, daemon=True)
            self.assertTrue(button.instate(["disabled"]))
            with patch("src.gui.check_updates", return_value=(ok, ok)):
                app._load_release_update()
                root.update()
            self.assertIn(i18n.tr("최신 버전  v{version}", version="").strip(), view.release_status_label["text"])
            self.assertTrue(button.instate(["!disabled"]))
            prompt.assert_not_called()
            latest = ReleaseInfo("v2.0.0", "", "")
            app._apply_release_update(ChannelResult(latest), failed)
            self.assertEqual(view.prerelease_status_label["text"], i18n.tr("프리릴리즈 확인 실패"))
            self.assertEqual(view.release_link_btn.winfo_manager(), "pack")
            prompt.assert_called_once_with(latest)
            app._apply_release_update(failed, ok)
            self.assertEqual(view.release_link_btn.winfo_manager(), "pack")
            self.assertEqual(view.release_status_label["text"], i18n.tr("업데이트 확인 실패\n현재 버전은 계속 사용할 수 있습니다."))


if __name__ == "__main__":
    unittest.main()
