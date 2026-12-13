"""Isolated stage 24 split read implementation. All clients are injected.
No default database IDs, secrets, networking, or Telegram operations.
"""
import sqlite3
import re

# The original price-alert query is retained after candidate discovery.
LOCAL_SQL = """WITH c AS (SELECT ad_id FROM candidates)
        SELECT k.ad_id,k.profile_id,p.proposed_bir_id AS bir_id,b.house AS bir_house,
               json_extract(b.detail_json,'$.nomerPomeschenia') AS unit_number,
               k.area AS kufar_area,k.rooms AS kufar_rooms,k.floor AS kufar_floor,k.address AS kufar_address,
               k.price_eur AS kufar_eur,json_extract(b.detail_json,'$.Rassrochka10_cena') AS bir_quick_eur,
               k.observed_at AS kufar_checked_at,b.detail_fetched_at AS bir_checked_at,
               CASE
                 WHEN ROUND(k.price_eur,0)<ROUND(json_extract(b.detail_json,'$.Rassrochka10_cena'),0) THEN 'PRICE_REVIEW'
                 WHEN ROUND(k.price_eur,0)>ROUND(json_extract(b.detail_json,'$.Rassrochka10_cena'),0) THEN 'PRICE_HIGHER'
                 ELSE 'NO_PRICE_GAP'
               END AS review_status,
               k.list_time,k.raw_json,
               a.bir_id AS previous_bir_id,a.kufar_eur AS previous_kufar,
               a.bir_eur AS previous_bir,a.is_lower AS previous_lower
        FROM c
        CROSS JOIN kufar_match_proposals p
        CROSS JOIN kufar_ads_live k
        CROSS JOIN bir_objects b
        LEFT JOIN kufar_reference_snapshot r ON r.ad_id=c.ad_id
        LEFT JOIN kufar_price_alert_state a ON a.ad_id=c.ad_id
        WHERE p.ad_id=c.ad_id AND p.level='ADDRESS_UNIQUE'
          AND k.ad_id=c.ad_id AND k.present=1 AND k.price_eur>0
          AND b.id=p.proposed_bir_id AND b.present=1
          AND (r.bir_id IS NULL OR r.bir_id=p.proposed_bir_id)
          AND json_extract(b.detail_json,'$.Rassrochka10_cena')>0
          AND json_extract(b.detail_json,'$.status')='Свободен'
          AND julianday(?)-julianday(k.observed_at)<2.0/24
          AND julianday(?)-julianday(b.detail_fetched_at)<1.0
    """

# Column names and types verified against the restored backup.
SCHEMA = {
    "kufar_match_proposals": "ad_id TEXT PRIMARY KEY, proposed_bir_id TEXT, level TEXT, candidate_count INTEGER, address_count INTEGER, area REAL, rooms INTEGER, floor INTEGER, address TEXT, computed_at TEXT",
    "bir_objects": "id TEXT PRIMARY KEY, house TEXT, listing_json TEXT, detail_json TEXT, first_seen TEXT, last_seen TEXT, present INTEGER, missing_checks INTEGER, detail_fetched_at TEXT",
    "kufar_ads_live": "ad_id TEXT PRIMARY KEY, profile_id TEXT, observed_at TEXT, list_time TEXT, price_eur REAL, price_byn REAL, area REAL, rooms INTEGER, floor INTEGER, address TEXT, title TEXT, url TEXT, raw_json TEXT, first_seen TEXT, last_seen TEXT, present INTEGER",
    "kufar_reference_snapshot": "ad_id TEXT PRIMARY KEY, bir_id TEXT",
    "kufar_price_alert_state": "ad_id TEXT PRIMARY KEY, bir_id TEXT, kufar_eur INTEGER, bir_eur INTEGER, is_lower INTEGER, updated_at TEXT",
}

def chunks(values, size=75):
    seq = sorted(set(values) - {None})
    for i in range(0, len(seq), size):
        yield seq[i:i+size]

# Force the existing primary key only for proven hot keyed lookups. The
# The restored schema and the fixture both have these primary-key indexes.
KEY_INDEX = {"bir_objects": "sqlite_autoindex_bir_objects_1",
             "kufar_ads_live": "sqlite_autoindex_kufar_ads_live_1"}

def keyed(db, table, key, values, fields="*", condition="", params=()):
    for part in chunks(values):
        marks = ",".join("?" for _ in part)
        index = KEY_INDEX.get(table) if key == {"bir_objects":"id","kufar_ads_live":"ad_id"}.get(table) else None
        hint = f" INDEXED BY {index}" if index else ""
        yield from db.query(f"SELECT {fields} FROM {table}{hint} WHERE {key} IN ({marks})" + condition, [*part, *params])

def read_changed_matches(ads, bir, bridge, since, clock, *, with_deferred=False):
    # Read each physical database independently; no SQLite ATTACH or cross-D1 JOIN.
    ids = {x["ad_id"] for x in ads.query("SELECT ad_id FROM kufar_bridge_events INDEXED BY kufar_bridge_events_time_ad WHERE observed_at > ?", [since])}
    ids.update(x["ad_id"] for x in bridge.query("SELECT ad_id FROM kufar_match_proposals INDEXED BY kufar_proposals_computed_ad WHERE computed_at > ?", [since]))
    bir_ids = {x["object_id"] for x in bir.query("SELECT DISTINCT object_id FROM bir_events INDEXED BY bir_events_time_object WHERE observed_at > ?", [since])}
    ids.update(x["ad_id"] for x in keyed(bridge, "kufar_match_proposals", "proposed_bir_id", bir_ids, "ad_id"))
    # A proposal waiting for durable delivery is not safe to use for a price alert.
    deferred = {r["ad_id"] for r in keyed(ads, "pending_proposals", "ad_id", ids, "ad_id")}
    ids.difference_update(deferred)
    if not ids:
        return ([], deferred) if with_deferred else []
    # Observe the target's version before and after the independent reads.
    versions_before = {r["ad_id"]:r["version"] for r in keyed(bridge, "proposal_applied_versions", "ad_id", ids)}
    p = list(keyed(bridge, "kufar_match_proposals", "ad_id", ids, "ad_id,proposed_bir_id,level", condition=" AND level='ADDRESS_UNIQUE'"))
    b = list(keyed(bir, "bir_objects", "id", (r["proposed_bir_id"] for r in p),
                   "id,house,detail_json,present,detail_fetched_at", condition=" AND present=1 AND json_extract(detail_json,'$.Rassrochka10_cena')>0 AND json_extract(detail_json,'$.status')='Свободен' AND julianday(?)-julianday(detail_fetched_at)<1.0", params=[clock]))
    valid = {r["id"] for r in b}
    k = list(keyed(ads, "kufar_ads_live", "ad_id", (r["ad_id"] for r in p if r["proposed_bir_id"] in valid),
                   "ad_id,profile_id,observed_at,list_time,price_eur,area,rooms,floor,address,raw_json,present", condition=" AND present=1 AND price_eur>0 AND julianday(?)-julianday(observed_at)<2.0/24", params=[clock]))
    eligible = {r["ad_id"] for r in k}
    deferred.update(r["ad_id"] for r in keyed(ads, "pending_proposals", "ad_id", eligible, "ad_id"))
    versions_after = {r["ad_id"]:r["version"] for r in keyed(bridge, "proposal_applied_versions", "ad_id", eligible)}
    deferred.update(i for i in eligible if versions_before.get(i) != versions_after.get(i))
    eligible.difference_update(deferred)
    ref = list(keyed(bridge, "kufar_reference_snapshot", "ad_id", eligible, "ad_id,bir_id"))
    state = list(keyed(bridge, "kufar_price_alert_state", "ad_id", eligible, "ad_id,bir_id,kufar_eur,bir_eur,is_lower"))
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        db.execute("CREATE TABLE candidates(ad_id TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO candidates VALUES(?)", [(i,) for i in eligible])
        for table, records in zip(SCHEMA, [p,b,k,ref,state]):
            db.execute(f"CREATE TABLE {table}({SCHEMA[table]})")
            if records:
                allowed = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                for record in records:
                    cols = [col for col in record if col in allowed]
                    db.execute(f"INSERT INTO {table}("+",".join(cols)+") VALUES("+",".join("?" for _ in cols)+")", [record[col] for col in cols])
        result = [dict(row) for row in db.execute(LOCAL_SQL,[clock,clock])]
        return (result, deferred) if with_deferred else result
    finally:
        db.close()

class SplitSnapshotReader:
    """Read-only adapter for the existing snapshot consumers and census.
    Reject arbitrary queries rather than falling back to a real database.
    """
    def __init__(self, bir, ads, bridge):
        self.routes = {"bir_scans":bir, "bir_objects":bir, "kufar_ads_live":ads,
                       "kufar_bridge_state":bridge, "kufar_import_scans":bridge,
                       "kufar_profiles":bridge}
    def query(self, sql, params=None):
        if not re.match(r"^\s*SELECT\b",sql,re.I) or re.search(r";|\b(?:JOIN|UNION|ATTACH|INSERT|UPDATE|DELETE|PRAGMA|WITH)\b",sql,re.I):
            raise ValueError("Unsupported snapshot query")
        tables = re.findall(r"\bFROM\s+([a-z_]+)\b",sql,re.I)
        if len(tables)!=1 or tables[0].lower() not in self.routes:
            raise ValueError("Unknown snapshot table")
        return self.routes[tables[0].lower()].query(sql,params)
