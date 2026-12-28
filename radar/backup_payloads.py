"""Offline validation of Radar backup payloads; no D1 or network access."""
from .radar_raw_storage import PREFIX, pack_text, pointer_info, resolve_pointer, unpack_text

TABLES = ("kufar_ads", "kufar_versions", "bir_objects", "bir_versions")


def verify_payloads(db):
    """Verify every packed payload and every reference in a restored SQLite DB."""
    packed = references = 0
    for table in TABLES:
        sql = ("SELECT ad_id,active,raw_json FROM kufar_ads" if table == "kufar_ads"
               else f"SELECT NULL,NULL,raw_json FROM {table}")
        for owner, active, value in db.execute(sql):
            ref = pointer_info(value)
            if ref is not None:
                if table != "kufar_ads" or active != 0:
                    raise ValueError("Reference outside inactive Kufar ads")
                target = db.execute(
                    "SELECT ad_id,raw_json FROM kufar_versions WHERE id=?",
                    (ref["version_id"],),
                ).fetchone()
                if target is None or target[0] != owner:
                    raise ValueError("Missing or mismatched Radar reference owner")
                resolve_pointer(ref, target[1])
                references += 1
            elif isinstance(value, str) and value.startswith(PREFIX):
                unpack_text(value)
                packed += 1
    return {"packed_payloads_verified": packed, "references_verified": references}


def payload_report(db):
    """Compression estimates use stored bytes, not expanded reference targets."""
    verification = verify_payloads(db)
    tables = {}
    for table in TABLES:
        n = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        total = db.execute(
            f"SELECT COALESCE(SUM(length(CAST(raw_json AS BLOB))),0) FROM {table}"
        ).fetchone()[0]
        sample = db.execute(
            f"SELECT raw_json FROM {table} WHERE rowid % ?=0 AND raw_json IS NOT NULL ORDER BY rowid LIMIT 150",
            (max(1, n // 150),),
        ).fetchall()
        before = sum(len(value.encode()) for (value,) in sample)
        after = sum(len((value if pointer_info(value) is not None else pack_text(value)).encode())
                    for (value,) in sample)
        tables[table] = {"rows": n, "raw_bytes": total, "sample_rows": len(sample),
                         "sample_before": before, "sample_after": after}
    return {"payload_verification": verification, "tables": tables}
