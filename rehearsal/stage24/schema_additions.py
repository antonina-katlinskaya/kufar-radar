"""DDL for the isolated split candidate, not an automatic migration.
Apply only after independently restoring and validating the experimental copies.
The keys are physical database roles, never production database IDs.
"""
ADDITIONS = {
    "bir": (
        "CREATE INDEX IF NOT EXISTS rehearsal_bir_scan_time ON bir_scans(checked_at DESC)",
    ),
    "ads": (
        "CREATE TABLE IF NOT EXISTS pending_proposals(ad_id TEXT PRIMARY KEY,version TEXT NOT NULL,payload TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS pending_proposals_version_ad ON pending_proposals(version,ad_id)",
    ),
    "bridge": (
        "CREATE INDEX IF NOT EXISTS rehearsal_kufar_scan_profile_time ON kufar_import_scans(profile_id,observed_at DESC)",
        "CREATE TABLE IF NOT EXISTS proposal_applied_versions(ad_id TEXT PRIMARY KEY,version TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS kufar_bridge_seen_state(profile_id TEXT PRIMARY KEY,seen_ids_json TEXT NOT NULL,pending_missing_json TEXT NOT NULL)",
    ),
}

def apply_to_sqlite_copies(*, bir, ads, bridge):
    """Explicit local sqlite3 connections only; no D1 API or network calls."""
    for role, conn in (("bir",bir),("ads",ads),("bridge",bridge)):
        if conn.__class__.__module__ != "sqlite3":
            raise TypeError("Only local sqlite3 connections are accepted")
        with conn:
            for sql in ADDITIONS[role]:
                conn.execute(sql)
