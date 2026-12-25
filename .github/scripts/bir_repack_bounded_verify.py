"""Read-only keyset verification; not a substitute for a cutover consistency guard."""
from bir_repack_rehearsal import COLS,SOURCE,TARGET
def verify_page(db, cursor=None, limit=200):
    if not 1<=limit<=200: raise ValueError("Invalid limit")
    # UNION includes keys missing from either side; bounded input on each side.
    condition="ad_id IS NOT NULL" if cursor is None else "ad_id>?"
    params=() if cursor is None else (cursor,)
    sql=f"""WITH a AS (SELECT ad_id FROM {SOURCE} WHERE {condition} ORDER BY ad_id LIMIT {limit}),
    b AS (SELECT ad_id FROM {TARGET} WHERE {condition} ORDER BY ad_id LIMIT {limit}),
    keys AS (SELECT ad_id FROM a UNION SELECT ad_id FROM b ORDER BY ad_id LIMIT {limit})
    SELECT keys.ad_id, CASE WHEN s.ad_id IS NULL OR t.ad_id IS NULL OR NOT ({' AND '.join('s.'+c+' IS t.'+c for c in COLS.split(','))}) THEN 1 ELSE 0 END AS mismatch
    FROM keys LEFT JOIN {SOURCE} s ON s.ad_id=keys.ad_id LEFT JOIN {TARGET} t ON t.ad_id=keys.ad_id ORDER BY keys.ad_id"""
    rows=db.query(sql,params+params)
    if any(r["mismatch"] for r in rows): raise RuntimeError("Verification mismatch")
    return {"checked":len(rows),"cursor":rows[-1]["ad_id"] if rows else cursor,"done":not rows}
