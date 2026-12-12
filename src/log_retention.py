"""Retention for EAB-owned diagnostics. Never follow links or delete arbitrary trees."""
from dataclasses import dataclass
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import stat
import tempfile
import threading
import time

logger = logging.getLogger(__name__)
_lock = threading.Lock()
HISTORY_SECONDS = 180
LOG_BYTES = 5 * 1024 * 1024
LIMITS = {'report': 10, 'unknown_events': 30, 'image_test': 5, 'debug': 10}
STAMP = r'\d{8}_\d{6}_'
FOLDERS = {
    'report': STAMP + r'\d{6}_[\w.-]+_[a-f0-9]{8}',
    'unknown_events': STAMP + r'\d{1,6}',
    'image_test': 'image_test_' + STAMP + r'[a-z0-9_]{8}',
    'exploration': r'chaos_(?:recruitment|knight)_[a-z0-9_]{8}',
}
FILES = {
    'report': r'report\.json|recent\.log|screen\.png|(?:failure|recognition_timeout)\.json',
    'history': r'frames\.json|\d+\.png',
    'scrolls': r'\d+_(?:normal|recovery|unknown)_(?:before|after)\.png',
    'unknown_events': r'\d+_(?:choices|result|selected|dialogue|failed)\.(?:json|png)',
    'image_test': r'screenshot\.png|masked_template\.png|template\.(?:png|jpe?g)',
    'debug': r'recognition\.jsonl(?:\.[12])?|failure_\d+\.(?:json|png)',
    'exploration': (
        r'current\.png|(?:failure|recognition_timeout)\.(?:json|png)|'
        r'\d+_(?:observed|before_input|before_scroll|completed|failed|hero_missing_or_cost_exceeded|'
        r'end|auto_enabled_once|rankup_completed|battle_defeat|expedition_summary)\.png'
    ),
}
CHILDREN = {'report': ('history', 'scrolls'), 'exploration': ('debug',)}


@dataclass
class CleanupResult:
    files: int = 0
    bytes_removed: int = 0
    skipped: int = 0


class BotLogHandler(RotatingFileHandler):
    def __init__(self, path):
        # A legacy unbounded log would otherwise become an oversized .1 backup.
        path = Path(path)
        try:
            if path.is_file() and _ordinary(path, directory=False) and path.stat().st_size > LOG_BYTES:
                self._trim_legacy(path)
        except OSError:
            logger.warning('이전 로그 크기 조정 실패', exc_info=True)
        super().__init__(path, maxBytes=LOG_BYTES, backupCount=3, encoding='utf-8')

    @staticmethod
    def _trim_legacy(path):
        temporary = None
        try:
            with path.open('rb') as source, tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                temporary = Path(out.name)
                source.seek(-LOG_BYTES, 2)
                source.readline(LOG_BYTES)
                out.write(source.read())
            temporary.replace(path)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)


def _ordinary(path, directory=True):
    info = path.lstat()
    if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)


def _entries(directory, result):
    try:
        if _ordinary(directory):
            return list(directory.iterdir())
    except FileNotFoundError:
        pass
    except OSError:
        result.skipped += 1
    return []


def _remove_file(path, result):
    try:
        if _ordinary(path, directory=False):
            size = path.stat().st_size
            path.unlink()
            result.files += 1
            result.bytes_removed += size
    except FileNotFoundError:
        pass
    except OSError:
        result.skipped += 1


def _remove_record(folder, kind, result):
    for path in _entries(folder, result):
        if path.name in CHILDREN.get(kind, ()):
            _remove_record(path, path.name, result)
        elif re.fullmatch(FILES[kind], path.name, re.IGNORECASE):
            _remove_file(path, result)
    try:
        if _ordinary(folder):
            folder.rmdir()  # Only empty directories. Preserve user-added attachments.
    except FileNotFoundError:
        pass
    except OSError:
        result.skipped += 1


def _prune(parent, kind, result, clear=False, cutoff=None):
    records = []
    for path in _entries(parent, result):
        if not re.fullmatch(FOLDERS[kind], path.name):
            continue
        try:
            if not _ordinary(path):
                continue
            modified = path.stat().st_mtime_ns
            if cutoff is not None and modified >= cutoff:
                continue
            if kind == 'exploration' and not (path / 'debug').exists():
                if clear or modified < time.time_ns() - HISTORY_SECONDS * 10**9:
                    _remove_record(path, kind, result)
                continue
            records.append((modified, path))
        except OSError:
            result.skipped += 1
    keep = 0 if clear else LIMITS['debug' if kind == 'exploration' else kind]
    for _, path in sorted(records, reverse=True)[keep:]:
        _remove_record(path, kind, result)


def trim_records(parent, kind):
    """Run on the producer thread after creating a record, never per frame."""
    with _lock:
        result = CleanupResult()
        parent = Path(parent).absolute()
        try:
            if all(_ordinary(p) for p in (parent, *parent.parents)):
                _prune(parent, kind, result)
        except OSError:
            result.skipped += 1
        if result.skipped:
            logger.info('일부 진단 기록 정리 보류 (%s): %d', kind, result.skipped)


def cleanup_logs(root, *, clear=False):
    """Prune old records or clear saved diagnostics on explicit confirmation."""
    result = CleanupResult()
    root = Path(root).absolute()
    cutoff = time.time_ns()
    with _lock:
        try:
            if not all(_ordinary(p) for p in (root, *root.parents)):
                result.skipped += 1
                return result
            _prune(root / 'report', 'report', result, clear, cutoff)
            for path in _entries(root, result):
                if clear and re.fullmatch(r'bot\.log\.[123]', path.name):
                    _remove_file(path, result)
                if not re.fullmatch(r'session_\d+', path.name) or not _ordinary(path):
                    continue
                if clear:
                    _remove_record(path / 'exploration', 'exploration', result)
                _prune(path, 'exploration', result, clear, cutoff)
                _prune(path, 'image_test', result, clear, cutoff)
                _prune(path / 'unknown_events', 'unknown_events', result, clear, cutoff)
        except OSError:
            result.skipped += 1
    return result
