"""Import only CeciliaBot's public static directory. Never execute site JavaScript."""
import json
import re
import subprocess
import urllib.request
from urllib.error import URLError

BASE = "https://ceciliabot.github.io/"
LIMIT = 4 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("Unexpected redirect")


def fetch(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "EAB-HeroDirectory/1.0"})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as response:
        data = response.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Static document exceeds size limit")
    return data.decode("utf-8-sig")


def unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return fields


def match(pattern, text):
    found = re.search(pattern, text)
    if not found:
        raise ValueError("Unexpected static translation format")
    return found[1]


def korean_names():
    index = match(r'src="(js/index\.[a-f0-9]+\.js)"', fetch(""))
    script = fetch(index)
    number = match(r'(\d+):"locales/ko-heroes-json"', script)
    suffix = match(r'\b' + number + r':"([a-f0-9]{8,64})"', script)
    chunk = fetch("js/locales/ko-heroes-json." + suffix + ".js")
    payload = match(r"JSON\.parse\('(\{.*?\})'\)", chunk)
    names = json.loads(payload, object_pairs_hook=unique)
    if not isinstance(names, dict) or not names:
        raise ValueError("Empty translation data")
    for name in names.values():
        checked_text(name)
    return names


def checked_text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 150 or not value.isprintable():
        raise ValueError("Invalid text")
    return value.strip()


def directory(text, names):
    rows = json.loads(text, object_pairs_hook=unique)
    if not isinstance(rows, dict) or len(rows) < 397:
        raise ValueError("Incomplete hero directory")
    result = {}
    for slug, row in rows.items():
        if not isinstance(row, dict) or checked_text(slug) != row["_id"]:
            raise ValueError("Invalid hero slug")
        code = checked_text(row["id"])
        if not re.fullmatch(r"c[0-9]{4,6}", code) or code in result:
            raise ValueError("Invalid or repeated hero code")
        if type(row["rarity"]) is not int or not 1 <= row["rarity"] <= 6:
            raise ValueError("Invalid rarity")
        if type(row["sex"]) is not int or not isinstance(row["tags"], list) or any(
                type(tag) is not int for tag in row["tags"]):
            raise ValueError("Invalid hero metadata")
        data = {k: row[k] for k in ("rarity", "sex", "tags")}
        data.update(slug=slug, name_en=checked_text(row["name"]))
        for key in ("attribute", "role", "zodiac"):
            if row[key] != "":
                data[key] = checked_text(row[key])
        if slug in names:
            data["name_ko"] = checked_text(names[slug])
        result[code] = data
    return result


def main():
    text = fetch("data/HeroDatabase.json")
    try:
        names = korean_names()
    except (ValueError, OSError, URLError):
        print("Korean labels unavailable. Keeping previous names.", flush=True)
        names = {}
    rows = directory(text, names)
    # Only hex digits enter the psql command stream.
    payload = json.dumps(rows, ensure_ascii=False).encode().hex()
    statement = f"SELECT * FROM public.sync_heroes(convert_from(decode('{payload}','hex'),'UTF8')::jsonb);"
    subprocess.run(["/usr/bin/psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-h",
                    "/var/run/postgresql", "-p", "15432", "-d", "eab_heroes"],
                   input=statement, text=True, check=True, timeout=40)


if __name__ == "__main__":
    main()
