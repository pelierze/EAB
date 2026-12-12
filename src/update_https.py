"""HTTPS for GitHub release lookups and verified package downloads."""
import logging
import ssl
import urllib.error
import urllib.request

import certifi

from .app_identity import RELEASE_REPOSITORY

logger = logging.getLogger(__name__)
# OpenSSL X509_V_ERR_UNABLE_TO_GET_ISSUER_CERT and ..._LOCALLY.
_MISSING_ISSUER = {2, 20}
_RELEASE_PREFIXES = (
    f"https://api.github.com/repos/{RELEASE_REPOSITORY}/releases",
    f"https://github.com/{RELEASE_REPOSITORY}/releases/download/",
)


def open_update_url(request: urllib.request.Request, *, timeout: int):
    """Keep system trust first. Retry only issuer lookup failures on official GETs."""
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except (urllib.error.URLError, ssl.SSLCertVerificationError) as exc:
        error = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if not (isinstance(error, ssl.SSLCertVerificationError)
                and getattr(error, "verify_code", None) in _MISSING_ISSUER
                and request.get_method() == "GET"
                and request.full_url.startswith(_RELEASE_PREFIXES)):
            raise
        logger.info("업데이트 인증서 발급자 확인 실패 (host=%s, code=%s), certifi %s로 재검증",
                    request.host, error.verify_code, certifi.__version__)

    context = ssl.create_default_context(cafile=certifi.where())
    response = urllib.request.urlopen(request, timeout=timeout, context=context)
    logger.info("업데이트 인증서 재검증 성공 (host=%s)", request.host)
    return response
