"""Map decoded game fields to the Fribbels scanner export format."""
import math
import re

from .gear_catalog import GEAR, HEROES
from .gear_catalog_sync import get_overlay

SLOTS = dict(weapon="Weapon", helm="Helmet", armor="Armor", neck="Necklace",
             ring="Ring", boot="Boots")
SLOT_LETTERS = {"w": "weapon", "h": "helm", "a": "armor", "n": "neck", "r": "ring", "b": "boot"}
GEAR_PATTERNS = (
    (re.compile(r"^e(?:c[bdgpqw]|d[bdgw])6([whanrb])(?:_craft)?(?:_chaos)?(_u)?$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 90 if m.group(2) else 85)),
    (re.compile(r"^e(?:c[bdgpqw]|d[bdgw])5([whanrb])(?:_craft)?(?:_chaos)?$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 70)),
    (re.compile(r"^e(?:c[bdgpqw]|d[bdgw])4([whanrb])(?:_craft)?$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 55)),
    (re.compile(r"^esp[a-z]+(?:_[a-z]+)?6([whanrb])\d*(?:_craft)?(?:_chaos)?(_u)?$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 90 if m.group(2) else 85)),
    (re.compile(r"^eal85([whanrb])(_u)?$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 90 if m.group(2) else 85)),
    (re.compile(r"^(?:eah|ela|ees|ewc)\d+([whanrb])$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 88)),
    (re.compile(r"^eeu[12]([whanrb])$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 80)),
    (re.compile(r"^evu6([whanrb])$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 80)),
    (re.compile(r"^eus5([whanrb])$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 71)),
    (re.compile(r"^eus6([whanrb])$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 85)),
    (re.compile(r"^etu(?:9|10)([whanrb])$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 70)),
    (re.compile(r"^emp\d+_([whanrb])$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 88)),
    (re.compile(r"^ecep_([whanrb])$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 88)),
    (re.compile(r"^econ[a-z]+_\d+([whanrb])_[as]$"),
     lambda m: (SLOT_LETTERS[m.group(1)], 88)),
)

SLOT_ALLOWED_MAIN = {
    "weapon": frozenset(("att",)),
    "helm": frozenset(("max_hp",)),
    "armor": frozenset(("def",)),
    "neck": frozenset(("att", "att_rate", "def", "def_rate", "max_hp", "max_hp_rate", "cri", "cri_dmg")),
    "ring": frozenset(("att", "att_rate", "def", "def_rate", "max_hp", "max_hp_rate", "acc", "res")),
    "boot": frozenset(("att", "att_rate", "def", "def_rate", "max_hp", "max_hp_rate", "speed")),
}
_SUFFIX_RE = re.compile(r"(?:_(?:craft|chaos|u\d*))+$")
_CONSTELLATION_SUFFIX_RE = re.compile(r"\d[whanrb]_[as]$")
_SLOT_SUFFIX_RE = re.compile(r"[\d_]([whanrb])\d?$")


def _infer_slot_from_code(code):
    if not isinstance(code, str) or not code.startswith("e") or len(code) < 3:
        return None
    s = _SUFFIX_RE.sub("", code)
    if _CONSTELLATION_SUFFIX_RE.search(s):
        s = s[:-2]
    match = _SLOT_SUFFIX_RE.search(s)
    return SLOT_LETTERS[match.group(1)] if match else None


def _infer_level_from_main(code, stat, base):
    reforged = isinstance(code, str) and code.endswith("_u")
    if stat == "att":
        if base >= 105:
            return 90
        if base >= 103:
            return 88
        if base >= 100:
            return 85
        if base >= 95:
            return 80
        if base >= 93:
            return 75
        if base >= 90:
            return 71
        if base >= 88:
            return 70
        if base >= 85:
            return 67
        return max(1, min(85, int(round(base * 85 / 100))))
    if stat == "max_hp":
        if base >= 567:
            return 90
        if base >= 553:
            return 88
        if base >= 540:
            return 85
        if base >= 513:
            return 80
        if base >= 499:
            return 75
        if base >= 486:
            return 71
        if base >= 472:
            return 70
        if base >= 459:
            return 67
        return max(1, min(85, int(round(base * 85 / 540))))
    if stat == "def":
        if base >= 62:
            return 90 if reforged else 88
        if base >= 60:
            return 85
        if base >= 57:
            return 80
        if base >= 55:
            return 75
        if base >= 52:
            return 70
        return max(1, min(85, int(round(base * 85 / 60))))
    if stat in ("att_rate", "def_rate", "max_hp_rate", "acc", "res"):
        if base >= 0.125:
            return 90 if reforged else 88
        if base >= 0.115:
            return 85
        if base >= 0.105:
            return 71
        if base >= 0.095:
            return 70
        if base >= 0.085:
            return 57
        return 55
    if stat == "cri":
        if base >= 0.115:
            return 90 if reforged else 88
        if base >= 0.105:
            return 85
        if base >= 0.095:
            return 78
        return 70
    if stat == "cri_dmg":
        if base >= 0.135:
            return 90 if reforged else 88
        if base >= 0.125:
            return 85
        if base >= 0.115:
            return 78
        return 70
    if stat == "speed":
        if base >= 9:
            return 90 if reforged else 88
        if base >= 8:
            return 85
        if base >= 7:
            return 70
        return 55
    return None


def _infer_gear_from_ops(code, ops):
    slot = _infer_slot_from_code(code)
    if slot is None or not ops or not isinstance(ops, (list, tuple)):
        return None
    main = ops[0]
    if not isinstance(main, (list, tuple)) or len(main) < 2:
        return None
    stat, base = main[0], main[1]
    if stat not in SLOT_ALLOWED_MAIN[slot]:
        return None
    if type(base) not in (int, float) or not math.isfinite(base) or base <= 0:
        return None
    level = _infer_level_from_main(code, stat, base)
    return (slot, level) if level is not None else None


def resolve_gear(code, ops=None):
    """Resolve slot and level from overlay, static catalog, family rules, or main-stat fallback."""
    overlay = get_overlay()
    if code in overlay["gear"]:
        return overlay["gear"][code]
    if code in GEAR:
        return GEAR[code]
    if isinstance(code, str):
        for pattern, resolver in GEAR_PATTERNS:
            match = pattern.match(code)
            if match:
                return resolver(match)
    if ops is not None:
        return _infer_gear_from_ops(code, ops)
    return None


def is_guardian_unit(unit, equipped_ids):
    """True for unequipped Guardian units (s-prefix codes outside HEROES)."""
    code = unit.get("code")
    overlay = get_overlay()
    return (isinstance(code, str) and code.startswith("s")
            and code not in HEROES and code not in overlay["heroes"]
            and str(unit.get("id")) not in equipped_ids)


def resolve_hero_name(unit, equipped_ids):
    """Return catalog English hero name, or code for unidentified playable/equipped units."""
    code = unit.get("code")
    overlay = get_overlay()
    if code in overlay["heroes"]:
        return overlay["heroes"][code]["en"]
    if code in HEROES:
        return HEROES[code]
    if isinstance(code, str) and code and (
            code.startswith("c") or str(unit.get("id")) in equipped_ids):
        return code
    return None


def hero_display_name(code, fallback_name, lang="ko"):
    """Localized display name for GUI table only (keeps exported JSON English)."""
    if lang == "ko":
        entry = get_overlay()["heroes"].get(code)
        if entry and entry.get("ko"):
            return entry["ko"]
    return fallback_name


def active_sets():
    """Return merged set_code -> Fribbels SetName mapping."""
    merged = dict(SETS)
    for key, meta in get_overlay()["sets"].items():
        merged[key] = meta["en"]
    return merged


def active_set_labels_ko():
    """Return merged Fribbels SetName (without 'Set') -> Korean label mapping."""
    labels = {}
    for meta in get_overlay()["sets"].values():
        labels[meta["en"].removesuffix("Set")] = meta["ko"]
    return labels
RANKS = ("Normal", "Good", "Rare", "Heroic", "Epic")
SETS = dict(acc="Hit", att="Attack", coop="Unity", counter="Counter", cri_dmg="Destruction",
            cri="Critical", immune="Immunity", max_hp="Health",
            penetrate="Penetration", rage="Rage", res="Resist", revenge="Revenge",
            scar="Injury", speed="Speed", vampire="Lifesteal", shield="Protection",
            torrent="Torrent", revenant="Reversal", riposte="Riposte", chase="Pursuit",
            opener="Warfare", weak="Weakening", might="Fervor")
SETS["def"] = "Defense"
SETS = {f"set_{key}": name + "Set" for key, name in SETS.items()}
STATS = {"att": "Attack", "def": "Defense", "max_hp": "Health", "speed": "Speed",
         "att_rate": "AttackPercent", "def_rate": "DefensePercent", "max_hp_rate": "HealthPercent",
         "res": "EffectResistancePercent", "acc": "EffectivenessPercent",
         "cri": "CriticalHitChancePercent", "cri_dmg": "CriticalHitDamagePercent",
         "coop": "DualAttackChancePercent"}


def number(x):
    if type(x) not in (float, int) or not math.isfinite(x):
        raise ValueError("invalid numeric value")
    return x


def value(stat, x):
    if stat not in STATS:
        raise ValueError("unknown stat")
    amount = number(x)
    if STATS[stat].endswith("Percent"):
        return math.floor(amount * 100 * 10 + 0.5) / 10
    return amount


def substats(ops):
    result = {}
    for op in ops:
        kind, amount, *flags = op
        amount = value(kind, amount)
        if kind not in result:
            result[kind] = dict(type=STATS[kind], value=amount, rolls=1)
            continue
        stat = result[kind]
        stat["value"] += amount
        tag = flags[0] if flags else None
        if tag == "c":
            stat["modified"] = True
        elif tag != "u":
            stat["rolls"] += 1
    return list(result.values())


def optimizer_export(doc):
    equipped_ids = {str(r["p"]) for r in doc["data"] if r.get("p") is not None}
    heroes = []
    for unit in doc["units"][0]:
        name = resolve_hero_name(unit, equipped_ids)
        if name:
            heroes.append(dict(id=unit["id"], code=unit["code"], name=name,
                               g=unit.get("g"), z=unit.get("z"),
                               stars=unit.get("g"), awaken=unit.get("z")))

    sets_map = active_sets()
    items = []
    for row in doc["data"]:
        code = row["code"]
        grade = row["g"]
        ops = row["op"]
        meta = resolve_gear(code, ops)
        if (meta is None or row["f"] not in sets_map or grade not in range(1, 6)
                or any(op[0] not in STATS for op in ops)):
            continue
        slot, level = meta
        kind, base = ops[0][:2]
        # Scanner files report the +15 projection even on unenhanced gear.
        maximum = number(base) * 5
        item = {k: row[k] for k in ("code", "id", "g", "f", "op", "e", "l", "p") if k in row}
        item.update(storage=bool(row.get("storage")), name="Unknown", type=slot, gear=SLOTS[slot], level=level,
                    rank=RANKS[grade - 1], set=sets_map[row["f"]],
                    enhance=min(15, max(0, len(ops) - grade) * 3),
                    mainStatValue=maximum, main=dict(type=STATS[kind], value=value(kind, maximum)),
                    substats=substats(ops[1:]), ingameId=row["id"],
                    ingameEquippedId=str(row.get("p", "undefined")))
        items.append(item)
    if not items:
        raise ValueError("no supported equipment")
    return {"items": items, "heroes": heroes}


def summarize_skipped(doc):
    """Aggregate non-identifying metadata for items/heroes skipped by optimizer_export."""
    from collections import Counter

    sets_map = active_sets()
    equipped_ids = {str(r["p"]) for r in doc["data"] if r.get("p") is not None}
    hero_counts = Counter()
    for unit in doc["units"][0]:
        if is_guardian_unit(unit, equipped_ids):
            continue
        if resolve_hero_name(unit, equipped_ids) is None:
            hero_counts[unit.get("code")] += 1

    reason_counts = Counter()
    groups = {}
    skipped_items_total = 0

    for row in doc["data"]:
        code = row["code"]
        set_code = row["f"]
        grade = row["g"]
        ops = row["op"]
        reasons = []
        if resolve_gear(code, ops) is None:
            reasons.append("unknown_code")
        if set_code not in sets_map:
            reasons.append("unknown_set")
        if grade not in range(1, 6):
            reasons.append("invalid_grade")
        unknown_stats = tuple(sorted({op[0] for op in ops if op[0] not in STATS}))
        if unknown_stats:
            reasons.append("unknown_stat")
        if not reasons:
            continue
        skipped_items_total += 1
        for r in reasons:
            reason_counts[r] += 1
        main_stat = ops[0][0] if ops else None
        main_base = ops[0][1] if ops and len(ops[0]) >= 2 else None
        key = (code, set_code, grade, main_stat, main_base, tuple(reasons), unknown_stats)
        entry = groups.get(key)
        if entry is None:
            entry = {
                "code": code,
                "set": set_code,
                "grade": grade,
                "main_stat": main_stat,
                "main_base": main_base,
                "reasons": reasons,
                "count": 0,
                "inventory_count": 0,
                "storage_count": 0,
            }
            if unknown_stats:
                entry["unknown_stats"] = list(unknown_stats)
            groups[key] = entry
        entry["count"] += 1
        if row.get("storage"):
            entry["storage_count"] += 1
        else:
            entry["inventory_count"] += 1

    items_summary = sorted(
        groups.values(),
        key=lambda e: (-e["count"], str(e["code"]), str(e["set"])),
    )
    hero_codes = dict(sorted(hero_counts.items(), key=lambda kv: (-kv[1], str(kv[0]))))
    return {
        "skipped_items_total": skipped_items_total,
        "by_reason": dict(sorted(reason_counts.items())),
        "items": items_summary,
        "skipped_heroes_total": sum(hero_counts.values()),
        "hero_codes": hero_codes,
    }


INGAME_SUBSTAT_WEIGHTS = {
    "AttackPercent": 1.0,
    "DefensePercent": 1.0,
    "HealthPercent": 1.0,
    "EffectivenessPercent": 1.0,
    "EffectResistancePercent": 1.0,
    "Speed": 2.0,
    "CriticalHitChancePercent": 1.6,
    "CriticalHitDamagePercent": 8.0 / 7.0,
    "Attack": 0.1,
    "Health": 0.02,
    "Defense": 0.15,
}


def _base_equipment_score(level, enhance):
    level = int(level or 0)
    enhance = int(enhance or 0)
    if level >= 88:
        max_base = 26.0
    elif level >= 85:
        max_base = 25.0
    elif level >= 78:
        max_base = 24.0
    elif level >= 75:
        max_base = 23.0
    elif level >= 70:
        max_base = 22.0
    else:
        max_base = max(0.0, round(level * 0.28))
    if enhance >= 15:
        return max_base
    return max_base * (0.2 + 0.04 * max(0, enhance))


def ingame_equipment_score(item):
    """Estimate Epic Seven's in-game Equipment Score for GUI display only."""
    score = _base_equipment_score(item.get("level", 0), item.get("enhance", 0))
    for sub in item.get("substats") or ():
        weight = INGAME_SUBSTAT_WEIGHTS.get(sub.get("type"), 0.0)
        val = sub.get("value", 0)
        if isinstance(val, (int, float)) and math.isfinite(val):
            score += val * weight
    return int(round(score))
