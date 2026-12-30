"""
Check whether a newer GitHub release or prerelease is available.
"""
import errno
import http.client
import json
import logging
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional

from .runtime_diagnostics import diagnostic_logger
from .update_https import open_update_url, retryable_certificate_error
from .app_identity import RELEASE_REPOSITORY, SUPPORTED_RELEASE_REPOSITORIES
from .version import APP_VERSION

logger = logging.getLogger(__name__)

DEFAULT_RELEASE_API_URL = f"https://api.github.com/repos/{RELEASE_REPOSITORY}/releases/latest"
DEFAULT_RELEASES_LIST_API_URL = f"https://api.github.com/repos/{RELEASE_REPOSITORY}/releases?per_page=20"
DEFAULT_RELEASES_PAGE_URL = f"https://github.com/{RELEASE_REPOSITORY}/releases/latest"
RELEASE_API_URLS = tuple(f"https://api.github.com/repos/{repo}/releases/latest"
                        for repo in SUPPORTED_RELEASE_REPOSITORIES)

STABLE_VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+$")
PRERELEASE_VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+-(alpha|beta|rc)[.-]?(\d+)$")
PRERELEASE_STAGE_RANKS = {"alpha": 1, "beta": 2, "rc": 3}


def parse_version(version: str) -> tuple[int, ...]:
    parts = []
    for part in str(version).strip().lstrip("vV").split("."):
        try:
            parts.append(int(part))
        except ValueError:
            digits = "".join(char for char in part if char.isdigit())
            if digits:
                parts.append(int(digits))
            break
    return tuple(parts)


def version_sort_key(version: str) -> tuple[int, int, int, int, int, int]:
    """Return a SemVer-compatible tuple ordering prereleases below stable releases."""
    cleaned = str(version).strip()
    base_text = cleaned.split("-", 1)[0]
    base_parts = list(parse_version(base_text))
    while len(base_parts) < 3:
        base_parts.append(0)
    major, minor, patch = base_parts[0], base_parts[1], base_parts[2]

    if STABLE_VERSION_RE.fullmatch(cleaned):
        return (major, minor, patch, 1, 0, 0)

    match = PRERELEASE_VERSION_RE.fullmatch(cleaned)
    if match:
        stage_rank = PRERELEASE_STAGE_RANKS[match.group(1)]
        pre_num = int(match.group(2))
        return (major, minor, patch, 0, stage_rank, pre_num)

    is_stable = 0 if "-" in cleaned else 1
    return (major, minor, patch, is_stable, 0, 0)


def is_newer_version(candidate: str, current: str) -> bool:
    """Return True if candidate version is strictly newer than current."""
    return version_sort_key(candidate) > version_sort_key(current)


@dataclass
class ReleaseInfo:
    version: str
    url: str
    name: str
    body: str = ""
    assets: tuple = ()
    prerelease: bool = False


def _build_release_info(
    payload: dict,
    fallback_page: str,
    prerelease: Optional[bool] = None,
) -> ReleaseInfo:
    version = str(payload.get("tag_name") or payload.get("name") or "").strip()
    url = str(payload.get("html_url") or fallback_page).strip()
    name = str(payload.get("name") or version or "새 릴리즈").strip()
    body = str(payload.get("body") or "").strip()

    if not version:
        raise ValueError("release version is missing")

    assets = tuple(payload.get("assets") or ())
    is_prerelease = bool(payload.get("prerelease", False)) if prerelease is None else bool(prerelease)
    return ReleaseInfo(
        version=version,
        url=url,
        name=name,
        body=body,
        assets=assets,
        prerelease=is_prerelease,
    )


def _fetch_json(api_url: str, max_bytes: int = 128 * 1024):
    request = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": f"EAB/{APP_VERSION}",
            "Accept": "application/vnd.github+json",
        },
    )
    with open_update_url(request, timeout=5) as response:
        if response.status != 200:
            raise RuntimeError(f"unexpected status: {response.status}")
        return json.loads(response.read(max_bytes).decode("utf-8"))


def _fetch_release_at(api_url: str) -> ReleaseInfo:
    payload = _fetch_json(api_url, max_bytes=128 * 1024)
    if not isinstance(payload, dict):
        raise ValueError("release response must be an object")
    fallback_page = api_url.replace("https://api.github.com/repos/", "https://github.com/")
    return _build_release_info(payload, fallback_page)


def fetch_latest_release(api_url: str = DEFAULT_RELEASE_API_URL) -> ReleaseInfo:
    # Explicit custom endpoints keep their previous single-address behavior.
    if api_url not in RELEASE_API_URLS:
        return _fetch_release_at(api_url)
    release = _fetch_release_at(api_url)
    if not STABLE_VERSION_RE.fullmatch(release.version):
        raise ValueError("release is not a stable version")
    return release


def fetch_latest_prerelease(api_url: str = DEFAULT_RELEASES_LIST_API_URL) -> Optional[ReleaseInfo]:
    """Fetch the newest non-draft GitHub prerelease matching supported prerelease tags."""
    payload = _fetch_json(api_url, max_bytes=512 * 1024)
    if not isinstance(payload, list):
        raise ValueError("releases list response must be an array")

    fallback_page = f"https://github.com/{RELEASE_REPOSITORY}/releases"
    candidates: list[ReleaseInfo] = []
    for item in payload:
        if not isinstance(item, dict) or item.get("draft") or not item.get("prerelease"):
            continue
        tag = str(item.get("tag_name") or item.get("name") or "").strip()
        if not (PRERELEASE_VERSION_RE.fullmatch(tag) or STABLE_VERSION_RE.fullmatch(tag)):
            continue
        candidates.append(_build_release_info(item, fallback_page, prerelease=True))

    if not candidates:
        return None
    return max(candidates, key=lambda rel: version_sort_key(rel.version))


@dataclass(frozen=True)
class ChannelResult:
    update: Optional[ReleaseInfo] = None
    failed: bool = False


RETRY_DELAYS = (1, 2)


def _log_check(level, message, *args):
    logger.log(level, message, *args)
    diagnostic_logger("updater").log(level, message, *args)


def _is_transient(error):
    if retryable_certificate_error(error):
        return True
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 500, 502, 503, 504) and not (error.headers or {}).get("Retry-After")
    if isinstance(error, socket.gaierror):
        return error.errno == socket.EAI_AGAIN
    return isinstance(error, (TimeoutError, ConnectionError, http.client.IncompleteRead)) or (
        isinstance(error, OSError) and error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH)
    )


def _check_channel(channel, fetch, api_url, current_version, stable_release=None):
    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        try:
            release = fetch(api_url)
        except Exception as exc:
            error = exc.reason if isinstance(exc, urllib.error.URLError) and not isinstance(
                exc, urllib.error.HTTPError
            ) else exc
            retry = attempt < attempts and _is_transient(error)
            code = getattr(error, "code", getattr(error, "errno", None))
            if isinstance(error, ssl.SSLCertVerificationError):
                code = getattr(error, "verify_code", code)
            _log_check(
                logging.WARNING, "%s 업데이트 확인 실패 (앱 v%s, 시도 %d/%d, %s, code=%s): %s [%s]",
                channel, current_version, attempt, attempts, type(error).__name__, code, error,
                f"{RETRY_DELAYS[attempt - 1]}초 후 재시도" if retry else "확인 종료",
            )
            if not retry:
                return ChannelResult(failed=True)
            time.sleep(RETRY_DELAYS[attempt - 1])
            continue
        if attempt > 1:
            _log_check(logging.INFO, "%s 업데이트 확인 재시도 성공 (시도 %d/%d)", channel, attempt, attempts)
        if release is None or not is_newer_version(release.version, current_version):
            return ChannelResult()
        if stable_release and not is_newer_version(release.version, stable_release.version):
            return ChannelResult()
        return ChannelResult(update=release)


def check_updates(
    current_version: str = APP_VERSION,
    release_api_url: str = DEFAULT_RELEASE_API_URL,
    prerelease_api_url: str = DEFAULT_RELEASES_LIST_API_URL,
) -> tuple[ChannelResult, ChannelResult]:
    stable = _check_channel("릴리즈", fetch_latest_release, release_api_url, current_version)
    pre = _check_channel("프리릴리즈", fetch_latest_prerelease, prerelease_api_url, current_version, stable.update)
    return stable, pre


def get_available_update(
    current_version: str = APP_VERSION,
    api_url: str = DEFAULT_RELEASE_API_URL,
) -> Optional[ReleaseInfo]:
    return _check_channel("릴리즈", fetch_latest_release, api_url, current_version).update


def get_available_prerelease(
    current_version: str = APP_VERSION,
    stable_release: Optional[ReleaseInfo] = None,
    api_url: str = DEFAULT_RELEASES_LIST_API_URL,
) -> Optional[ReleaseInfo]:
    return _check_channel("프리릴리즈", fetch_latest_prerelease, api_url, current_version, stable_release).update


def get_available_updates(
    current_version: str = APP_VERSION,
    release_api_url: str = DEFAULT_RELEASE_API_URL,
    prerelease_api_url: str = DEFAULT_RELEASES_LIST_API_URL,
) -> tuple[Optional[ReleaseInfo], Optional[ReleaseInfo]]:
    stable, pre = check_updates(current_version, release_api_url, prerelease_api_url)
    return stable.update, pre.update
