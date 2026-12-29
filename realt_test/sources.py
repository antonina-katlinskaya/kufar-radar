"""Read archived collector snapshots without changing the collector."""
import csv
import io
import json
import re
import os
import time
from urllib.error import HTTPError, URLError
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

from realt_test.policy import created_in_window
from realt_test.backdated import material_change

REPOSITORY = "antonina-katlinskaya/realt-collector"
TRACKED = {
    "cd9285f2-3506-4986-af06-7749b55924e7": "Алёна Довгун",
    "77ff7ab0-6e68-11ee-818e-0935d63487ea": "Ирина Барашенко",
    "53504f40-a386-11ec-beec-b72528b8f1cb": "Анастасия Биянова",
    "5f3a9050-b4b1-11f0-a915-7b17e0ec0a88": "Анна Зенкевич",
    "25ad48c4-facc-4b01-a773-0bb74a2d4fbc": "Жанна Вакуленчик",
    "d6a0a26a-26a6-11ec-ae6c-dee111c4eff3": "Хатковская",
    "34633f40-36a4-11ee-8a99-5ffd904b1079": "Дмитрий Спиридонов",
    "4e8505e0-c222-11ec-bd7c-83ed5d8015b5": "Дарья Иванова",
    "750be340-cf0a-11ee-a145-7b28109f3934": "Ольга Михальченко",
}
EMAILS = {
    "i.s.barashenko@minsk.etagi.com": "Ирина Барашенко",
    "a.v.biyanova@minsk.etagi.com": "Анастасия Биянова",
    "a.p.zenkevich@minsk.etagi.com": "Анна Зенкевич",
    "zh.a.vakulenchik@minsk.etagi.com": "Жанна Вакуленчик",
}


def fetch(url):
    headers={"User-Agent": "Realt-private-audit"}
    token=os.getenv("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"]="Bearer "+token
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers=headers), timeout=60) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code not in (500, 502, 503, 504) or attempt == 2:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2 ** (attempt + 1))


def created_since_baseline(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z","+00:00")).date().isoformat() >= "2026-10-23"
    except (TypeError, ValueError):
        return False


def merge_snapshots(snapshots):
    selected = {}
    for observed_at, rows in sorted(snapshots, key=lambda v: v[0]):
        for row in rows:
            who = TRACKED.get(str(row.get("userUuid") or ""))
            email_who = EMAILS.get(str(row.get("contactEmail") or "").strip().lower())
            if who and email_who and who != email_who:
                raise RuntimeError("Conflicting employee identity in Realt snapshot")
            if not who or (os.getenv("REALT_CONTINUOUS") != "1" and not created_in_window(row.get("createdAt"))):
                continue
            key = str(row.get("uuid") or "")
            if not key:
                raise RuntimeError("Selected listing has no UUID")
            old = selected.get(key)
            edits = list(old.get("material_edits", [])) if old else []
            if old:
                edit = material_change(old, row, observed_at)
                if edit and (not edits or edits[-1] != edit):
                    edits.append(edit)
            selected[key] = {**row, "person": who, "last_seen_at": observed_at,
                             "first_seen_at": old["first_seen_at"] if old else observed_at,
                             "material_edits": edits}
    values = list(selected.values())
    if os.getenv('REALT_CONTINUOUS') == '1':
        values = [row for row in values if created_since_baseline(row.get('createdAt')) or row.get('material_edits')]
    return values


def load_realt():
    tree = json.loads(fetch(f"https://api.github.com/repos/{REPOSITORY}/git/trees/main?recursive=1"))
    if tree.get("truncated"):
        raise RuntimeError("Collector archive tree is incomplete")
    ref = tree["sha"]
    raw_base = f"https://raw.githubusercontent.com/{REPOSITORY}/{ref}/"
    paths = sorted(v["path"] for v in tree["tree"] if re.fullmatch(
        r"data/raw/2026-10-(23|24|25|26)_\d{2}-\d{2}_etazhi.json", v["path"]))
    if not {f"2026-10-{d}" for d in range(23, 26)}.issubset({p[9:19] for p in paths}):
        raise RuntimeError("Missing 23-25 October archive")
    snapshots = []
    for path in paths:
        data = json.loads(fetch(raw_base + path))
        snapshots.append((data["snapshot_at"], data["minsk_mir_objects"]))
    current = list(csv.DictReader(io.StringIO(fetch(raw_base + "data/analytics/current_listings.csv").decode("utf-8-sig"))))
    if not current:
        raise RuntimeError("Current Realt snapshot is empty")
    current_ids = {str(r["uuid"]) for r in current}
    snapshots.append((max(r["snapshot_at"] for r in current), current))
    rows = merge_snapshots(snapshots)
    for row in rows:
        row["present_in_latest_snapshot"] = str(row["uuid"]) in current_ids
    return rows, {"source_ref": ref, "archive_paths": paths,
                  "archive_snapshots": len(paths), "latest_snapshot_at": snapshots[-1][0],
                  "latest_source_rows": len(current)}
