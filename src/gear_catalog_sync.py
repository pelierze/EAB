"""Dynamic catalog overlay cache with strict schema validation and local fallback."""
import json
import os
from pathlib import Path
import re
import tempfile

CODE_RE = re.compile(r"^c[0-9]{4,6}$")
SET_RE = re.compile(r"^set_[a-z0-9_]+$")
VALID_SLOTS = {"weapon", "helm", "armor", "neck", "ring", "boot"}


def cache_path():
    return Path(os.environ.get("LOCALAPPDATA", ".")) / "EAB/gear/catalog-cache.json"


def validate_catalog(data):
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    heroes = {}
    raw_heroes = data.get("heroes")
    if not isinstance(raw_heroes, dict):
        return None
    for code, entry in raw_heroes.items():
        if not isinstance(code, str) or not CODE_RE.fullmatch(code) or not isinstance(entry, dict):
            continue
        en = entry.get("en")
        ko = entry.get("ko")
        if not isinstance(en, str) or not en.strip():
            continue
        clean = {"en": en.strip()}
        if isinstance(ko, str) and ko.strip():
            clean["ko"] = ko.strip()
        heroes[code] = clean

    gear = {}
    raw_gear = data.get("gear")
    if raw_gear is not None:
        if not isinstance(raw_gear, dict):
            return None
        for code, meta in raw_gear.items():
            if (isinstance(code, str) and code and isinstance(meta, list)
                    and len(meta) == 2 and meta[0] in VALID_SLOTS
                    and type(meta[1]) is int and 1 <= meta[1] <= 100):
                gear[code] = (meta[0], meta[1])

    sets = {}
    raw_sets = data.get("sets")
    if raw_sets is not None:
        if not isinstance(raw_sets, dict):
            return None
        for key, meta in raw_sets.items():
            if (isinstance(key, str) and SET_RE.fullmatch(key) and isinstance(meta, dict)
                    and isinstance(meta.get("en"), str) and meta["en"].endswith("Set")
                    and isinstance(meta.get("ko"), str) and meta["ko"].strip()):
                sets[key] = {"en": meta["en"].strip(), "ko": meta["ko"].strip()}

    if not heroes and not gear and not sets:
        return None
    return {"heroes": heroes, "gear": gear, "sets": sets}


_active_overlay = None


def _read_cache_file(path=None):
    target = path or cache_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None, None
        overlay = validate_catalog(raw.get("catalog"))
        etag = raw.get("etag") if isinstance(raw.get("etag"), str) else None
        return etag, overlay
    except Exception:
        return None, None


def _write_cache_file(etag, raw_catalog, path=None):
    target = path or cache_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"etag": etag, "catalog": raw_catalog}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp_file:
        tmp_path = Path(tmp_file.name)
        try:
            tmp_file.write(payload)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    os.replace(tmp_path, target)


def get_overlay():
    global _active_overlay
    if _active_overlay is None:
        _, cached = _read_cache_file()
        _active_overlay = cached or {"heroes": {}, "gear": {}, "sets": {}}
    return _active_overlay


def set_overlay(overlay):
    global _active_overlay
    _active_overlay = overlay or {"heroes": {}, "gear": {}, "sets": {}}


def refresh_catalog(fetcher=None):
    """Best-effort ETag refresh of the dynamic catalog. Never raises."""
    if fetcher is None:
        from .gear_access import fetch_catalog
        fetcher = fetch_catalog
    etag, cached = _read_cache_file()
    try:
        status, new_etag, raw = fetcher(etag=etag)
        if status == 304 and cached is not None:
            set_overlay(cached)
            return True
        if status == 200 and raw:
            parsed = json.loads(raw)
            validated = validate_catalog(parsed)
            if validated is not None:
                _write_cache_file(new_etag, parsed)
                set_overlay(validated)
                return True
    except Exception:
        pass
    if cached is not None:
        set_overlay(cached)
    return False
