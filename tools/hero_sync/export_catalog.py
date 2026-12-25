"""Export public hero directory + optional gear/set overrides to static JSON."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

CODE_RE = re.compile(r"^c[0-9]{4,6}$")
SLOT_SET = {"weapon", "helm", "armor", "neck", "ring", "boot"}
SET_RE = re.compile(r"^set_[a-z0-9_]+$")

DEFAULT_SETS = {
    "set_acc": {"en": "HitSet", "ko": "적중"},
    "set_att": {"en": "AttackSet", "ko": "공격"},
    "set_coop": {"en": "UnitySet", "ko": "협공"},
    "set_counter": {"en": "CounterSet", "ko": "반격"},
    "set_cri_dmg": {"en": "DestructionSet", "ko": "파멸"},
    "set_cri": {"en": "CriticalSet", "ko": "치명"},
    "set_def": {"en": "DefenseSet", "ko": "방어"},
    "set_immune": {"en": "ImmunitySet", "ko": "면역"},
    "set_max_hp": {"en": "HealthSet", "ko": "생명"},
    "set_penetrate": {"en": "PenetrationSet", "ko": "관통"},
    "set_rage": {"en": "RageSet", "ko": "분노"},
    "set_res": {"en": "ResistSet", "ko": "저항"},
    "set_revenge": {"en": "RevengeSet", "ko": "복수"},
    "set_scar": {"en": "InjurySet", "ko": "상처"},
    "set_speed": {"en": "SpeedSet", "ko": "속도"},
    "set_vampire": {"en": "LifestealSet", "ko": "흡혈"},
    "set_shield": {"en": "ProtectionSet", "ko": "수호"},
    "set_torrent": {"en": "TorrentSet", "ko": "격류"},
    "set_revenant": {"en": "ReversalSet", "ko": "역습"},
    "set_riposte": {"en": "RiposteSet", "ko": "응수"},
    "set_chase": {"en": "PursuitSet", "ko": "추격"},
    "set_opener": {"en": "WarfareSet", "ko": "개전"},
    "set_weak": {"en": "WeakeningSet", "ko": "쇠약"},
    "set_might": {"en": "FervorSet", "ko": "광폭"},
}


def fetch_heroes_from_psql():
    query = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) "
        "FROM (SELECT code, name_en, name_ko FROM public.heroes ORDER BY code) t;"
    )
    output = subprocess.check_output(
        [
            "/usr/bin/psql", "-X", "-w", "-t", "-A", "-v", "ON_ERROR_STOP=1",
            "-h", "/var/run/postgresql", "-p", "15432", "-d", "eab_heroes",
            "-c", query,
        ],
        text=True,
        timeout=30,
    )
    rows = json.loads(output.strip() or "[]")
    if not isinstance(rows, list) or len(rows) < 300:
        raise ValueError("Unexpectedly small hero catalog from PostgreSQL")
    return rows


def build_catalog(rows, overrides=None, generated_at=None):
    heroes = {}
    for row in rows:
        code = row.get("code")
        name_en = row.get("name_en")
        name_ko = row.get("name_ko")
        if not isinstance(code, str) or not CODE_RE.fullmatch(code):
            raise ValueError(f"Invalid hero code: {code!r}")
        if not isinstance(name_en, str) or not name_en.strip():
            raise ValueError(f"Missing English name for {code}")
        entry = {"en": name_en.strip()}
        if isinstance(name_ko, str) and name_ko.strip():
            entry["ko"] = name_ko.strip()
        heroes[code] = entry

    gear = {}
    sets = {k: dict(v) for k, v in DEFAULT_SETS.items()}

    if overrides:
        if not isinstance(overrides, dict):
            raise ValueError("overrides must be an object")
        for code, meta in (overrides.get("gear") or {}).items():
            if (not isinstance(code, str) or not code or not isinstance(meta, list)
                    or len(meta) != 2 or meta[0] not in SLOT_SET
                    or type(meta[1]) is not int or not 1 <= meta[1] <= 100):
                raise ValueError(f"Invalid gear override: {code!r}")
            gear[code] = [meta[0], meta[1]]
        for key, meta in (overrides.get("sets") or {}).items():
            if (not isinstance(key, str) or not SET_RE.fullmatch(key)
                    or not isinstance(meta, dict)
                    or not isinstance(meta.get("en"), str) or not meta["en"].endswith("Set")
                    or not isinstance(meta.get("ko"), str) or not meta["ko"].strip()):
                raise ValueError(f"Invalid set override: {key!r}")
            sets[key] = {"en": meta["en"].strip(), "ko": meta["ko"].strip()}
        for code, meta in (overrides.get("heroes") or {}).items():
            if not isinstance(code, str) or not CODE_RE.fullmatch(code) or not isinstance(meta, dict):
                raise ValueError(f"Invalid hero override: {code!r}")
            name_en = meta.get("en")
            name_ko = meta.get("ko")
            if not isinstance(name_en, str) or not name_en.strip():
                raise ValueError(f"Missing English hero override for {code}")
            entry = {"en": name_en.strip()}
            if isinstance(name_ko, str) and name_ko.strip():
                entry["ko"] = name_ko.strip()
            heroes[code] = entry

    return {
        "schema_version": 1,
        "generated_at": generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "heroes": heroes,
        "gear": gear,
        "sets": sets,
    }


def write_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp_file:
        tmp_path = Path(tmp_file.name)
        try:
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
            if os.name == "posix":
                os.fchmod(tmp_file.fileno(), 0o644)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    os.replace(tmp_path, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Export static EAB gear/hero catalog JSON")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--overrides", type=Path)
    args = parser.parse_args(argv)

    overrides = None
    if args.overrides and args.overrides.exists():
        overrides = json.loads(args.overrides.read_text(encoding="utf-8"))
    catalog = build_catalog(fetch_heroes_from_psql(), overrides)
    payload = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    write_atomic(args.output, payload)
    print(f"Exported catalog: {len(catalog['heroes'])} heroes, {len(catalog['gear'])} gear, {len(catalog['sets'])} sets")


if __name__ == "__main__":
    main()
