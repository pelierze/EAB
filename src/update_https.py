"""HTTPS for GitHub release lookups and verified package downloads."""
import ssl
import urllib.error
import urllib.request

import certifi

from .app_identity import RELEASE_REPOSITORY
from .runtime_diagnostics import diagnostic_logger

_RELEASE_API = f"https://api.github.com/repos/{RELEASE_REPOSITORY}/releases"


def retryable_certificate_error(error):
    # Missing issuer (2, 20) or an expired certificate in the selected chain (10).
    return isinstance(error, ssl.SSLCertVerificationError) and getattr(error, "verify_code", None) in (2, 10, 20)


def _official_get(request):
    url = request.full_url.partition("?")[0]
    return request.get_method() == "GET" and (
        url in (_RELEASE_API, _RELEASE_API + "/latest")
        or url.startswith(f"https://github.com/{RELEASE_REPOSITORY}/releases/download/")
    )


def open_update_url(request: urllib.request.Request, *, timeout: int):
    """Keep system trust first. Rebuild the chain with independent roots for official GETs."""
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except (urllib.error.URLError, ssl.SSLCertVerificationError) as exc:
        error = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if not (retryable_certificate_error(error) and _official_get(request)):
            raise
        logger = diagnostic_logger("updater")
        logger.info("업데이트 인증서 확인 실패 (host=%s, code=%s), certifi %s로 재검증",
                    request.host, error.verify_code, certifi.__version__)

    context = ssl.create_default_context(cafile=certifi.where())
    try:
        response = urllib.request.urlopen(request, timeout=timeout, context=context)
    except OSError as exc:
        error = getattr(exc, "reason", exc)
        logger.warning("업데이트 인증서 재검증 연결 실패 (host=%s, code=%s): %s",
                       request.host, getattr(error, "verify_code", None), error)
        raise
    logger.info("업데이트 인증서 재검증 성공 (host=%s)", request.host)
    return response
