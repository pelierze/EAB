"""Atomic per-session persistent settings storage across all GUI tabs."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict


def get_session_settings_path() -> Path:
    """Return persistent per-user session settings path under LOCALAPPDATA."""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    return base / "SecretShopBot-E7" / "session-settings.json"


def load_session_settings_store(path: Path) -> Dict[str, Any]:
    """Load the session settings JSON store, falling back to an empty store."""
    try:
        if not path.exists():
            return {"sessions": {}}
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"sessions": {}}
        sessions = raw.get("sessions")
        if not isinstance(sessions, dict):
            raw = {**raw, "sessions": {}}
        return raw
    except (OSError, ValueError):
        return {"sessions": {}}


def save_session_settings_store(path: Path, data: Dict[str, Any]) -> None:
    """Persist the settings dictionary atomically to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        if temporary and Path(temporary).exists():
            try:
                Path(temporary).unlink()
            except OSError:
                pass


def update_session_settings(path: Path, session_id: str, session_payload: Dict[str, Any]) -> None:
    """Atomically update one session's saved settings without clobbering others."""
    data = load_session_settings_store(path)
    sessions = dict(data.get("sessions") or {})
    sessions[session_id] = session_payload
    data["sessions"] = sessions
    save_session_settings_store(path, data)


def update_active_session(path: Path, session_id: str) -> None:
    """Atomically record the currently selected top-level session ID."""
    data = load_session_settings_store(path)
    data["active_session"] = session_id
    save_session_settings_store(path, data)
