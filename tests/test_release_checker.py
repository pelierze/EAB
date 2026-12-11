import json
import unittest
from unittest.mock import Mock, patch

from src.release_checker import (
    ReleaseInfo,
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


if __name__ == "__main__":
    unittest.main()
