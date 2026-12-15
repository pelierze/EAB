"""Map decoded game fields to the Fribbels scanner export format."""
import math

from .gear_catalog import GEAR, HEROES

SLOTS = dict(weapon="Weapon", helm="Helmet", armor="Armor", neck="Necklace",
             ring="Ring", boot="Boots")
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
    heroes = []
    for unit in doc["units"][0]:
        name = HEROES.get(unit["code"])
        if name:
            heroes.append(dict(id=unit["id"], code=unit["code"], name=name,
                               g=unit.get("g"), z=unit.get("z"),
                               stars=unit.get("g"), awaken=unit.get("z")))

    items = []
    for row in doc["data"]:
        code = row["code"]
        grade = row["g"]
        ops = row["op"]
        if (code not in GEAR or row["f"] not in SETS or grade not in range(1, 6)
                or any(op[0] not in STATS for op in ops)):
            continue
        slot, level = GEAR[code]
        kind, base = ops[0][:2]
        # Scanner files report the +15 projection even on unenhanced gear.
        maximum = number(base) * 5
        item = {k: row[k] for k in ("code", "id", "g", "f", "op", "e", "l", "p") if k in row}
        item.update(storage=bool(row.get("storage")), name="Unknown", type=slot, gear=SLOTS[slot], level=level,
                    rank=RANKS[grade - 1], set=SETS[row["f"]],
                    enhance=min(15, max(0, len(ops) - grade) * 3),
                    mainStatValue=maximum, main=dict(type=STATS[kind], value=value(kind, maximum)),
                    substats=substats(ops[1:]), ingameId=row["id"],
                    ingameEquippedId=str(row.get("p", "undefined")))
        items.append(item)
    if not items:
        raise ValueError("no supported equipment")
    return {"items": items, "heroes": heroes}
