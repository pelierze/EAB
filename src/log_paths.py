"""Shared paths for the GUI, the standalone updater and early startup."""
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from uuid import uuid4

MODULES = {'shop': 'secret_shop', 'chaos': 'exploration', 'penguin': 'penguin',
           'event': 'event', 'image_test': 'image_test'}
GEAR_DIAGNOSTIC = re.compile(r'EAB-gear-(?:error-\d{8}-\d{6}-\d{6}|\d{8}-\d{6}-\d{6}-skipped)\.json')


def installation():
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def user_bases():
    yield Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
    yield Path(tempfile.gettempdir())


def candidates(install_root=None):
    root = install_root or installation()
    if not root.name.startswith('.e7-update-'):
        yield root / 'logs'
    for base in user_bases():
        yield base / 'EAB/logs'


def log_root(install_root=None):
    for root in candidates(install_root):
        try:
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=root):
                return root
        except OSError:
            continue
    raise OSError('No writable EAB log directory')


def _linked(path):
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _transfer(source, destination, *, copy=False):
    """Never replace an existing file or follow a redirected directory."""
    if not source.exists() or any(_linked(p) for p in (source, *source.parents)):
        return
    if any(_linked(p) for p in (destination, *destination.parents)):
        return
    if destination.exists():
        if copy:
            return
        destination = destination.with_name(destination.name + '.previous-' + uuid4().hex[:8])
    destination.parent.mkdir(parents=True, exist_ok=True)
    if copy:
        if source.is_file():
            with source.open('rb') as src, destination.open('xb') as out:
                shutil.copyfileobj(src, out)
    else:
        source.rename(destination)


def migrate_logs(install, root):
    """Move installation-owned history. Shared per-user diagnostics stay intact."""
    old = install / '_internal/logs'
    if old == root:
        return
    logger = logging.getLogger(__name__)

    def move(src, dst, *, copy=False):
        try:
            _transfer(src, dst, copy=copy)
        except OSError:
            logger.warning('로그 이전 보류: %s', src, exc_info=True)

    def entries(folder):
        try:
            if folder.is_dir() and not any(_linked(p) for p in (folder, *folder.parents)):
                return list(folder.iterdir())
        except OSError:
            logger.warning('이전 로그 폴더 확인 실패: %s', folder)
        return []

    for path in entries(old):
        if path.name == 'report':
            for record in entries(path):
                move(record, root / 'report' / record.name)
        elif re.fullmatch(r'bot\.log(?:\.[123])?', path.name):
            move(path, root / 'system' / path.name)
        elif re.fullmatch(r'session_\d+', path.name):
            for item in entries(path):
                mode = 'legacy'
                if item.name.startswith(('chaos_', 'exploration', 'unknown_events')):
                    mode = 'exploration'
                elif item.name.startswith('image_test_'):
                    mode = 'image_test'
                elif item.name == 'penguin_screen.png':
                    mode = 'penguin'
                elif item.name in ('shop_debug', 'current_screen.png', 'debug_refresh_button.png'):
                    mode = 'secret_shop'
                move(item, root / mode / path.name / item.name)
        else:
            move(path, root / 'legacy' / path.name)

    # Only empty legacy containers may be removed. Leave locked files in place.
    for path in entries(old):
        if path.name == 'report' or re.fullmatch(r'session_\d+', path.name):
            if not _linked(path):
                try:
                    path.rmdir()
                except OSError:
                    pass
    if not _linked(old) and not _linked(old.parent):
        try:
            old.rmdir()
        except OSError:
            pass
    for path in entries(install / 'gears/diagnostics'):
        if GEAR_DIAGNOSTIC.fullmatch(path.name):
            move(path, root / 'gear' / path.name)
    for path in entries(install / 'update_logs'):
        if re.fullmatch(r'updater\.log(?:\.[123])?', path.name):
            move(path, root / 'update' / path.name)
    for base in user_bases():
        for app in ('SecretShopBot-E7', 'EAB'):
            for path in entries(base / app / 'logs'):
                if re.fullmatch(r'(?:startup|launcher|updater)\.log(?:\.[123])?', path.name):
                    move(path, root / 'legacy' / app / path.name, copy=True)
