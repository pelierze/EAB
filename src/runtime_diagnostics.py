"""Small, stdlib-only diagnostics available before GUI imports and updates."""
import logging
from logging.handlers import RotatingFileHandler

from .log_paths import candidates


def diagnostic_logger(kind, *, install_root=None):
    logger = logging.getLogger('e7.diagnostics.' + kind)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    section = 'update' if kind == 'updater' else 'system'
    for root in candidates(install_root):
        directory = root / section
        try:
            directory.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(directory / (kind + '.log'),
                                          maxBytes=2 * 1024**2, backupCount=3,
                                          encoding='utf-8')
            handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
            logger.addHandler(handler)
            break
        except OSError:
            continue
    else:
        logger.addHandler(logging.NullHandler())
    return logger


def close_diagnostic_logger(kind):
    logger = logging.getLogger('e7.diagnostics.' + kind)
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()


def _log_file(logger):
    return next((handler.baseFilename for handler in logger.handlers
                 if isinstance(handler, RotatingFileHandler)), None)


def diagnostic_path(logger):
    return _log_file(logger) or '로그 파일을 만들 수 없습니다.'


def update_failure_hint(logger, translate=lambda text: text):
    path = _log_file(logger)
    if path is None:
        return translate('로그를 저장하지 못했습니다. 오류 화면을 캡처해 이슈에 첨부해 주세요.')
    return translate('이슈에 아래 updater.log 파일을 첨부해 주세요.\n{path}').format(path=path)
