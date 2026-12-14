"""Build a separate encrypted retention candidate. Never writes to Cloudflare.
Keep original checkpoint and all unrelated rows; no automatic activation.
"""
import base64,contextlib,gzip,json,sqlite3,tempfile,shutil
from pathlib import Path
from rehearsal.stage27.envelope import recover,seal,sha,canonical

REFS=("kufar_ads_live","kufar_bridge_seen_state","kufar_bridge_state",
      "kufar_employee_profile_map","kufar_import_scans","kufar_profile_cycle_seen",
      "kufar_reference_snapshot")
def require(x,m):
    if not x:raise RuntimeError(m)
def dump(o):
    return json.dumps(o,ensure_ascii=False,separators=(",",":"),allow_nan=False)
def original(value):
    o=json.loads(value)
    require(isinstance(o,dict),"Invalid raw card")
    if "_radar_raw_ref" in o or "_radar_return_sha256" in o:return None
    if o.get("_radar_raw_v")==1:
        b=gzip.decompress(base64.b64decode(o["_radar_raw_gzip"],validate=True))
        require(sha(b)==o["_radar_raw_sha256"],"Compressed card digest differs")
        return b,json.loads(b)
    return value.encode(),o
def projection(o):
    result={k:o[k] for k in ("category","account_id","account_parameters") if k in o}
    if "ad_parameters" in o:
        result["ad_parameters"]=[x for x in o["ad_parameters"] or [] if isinstance(x,dict) and x.get("p") in ("category","year_built")]
    return result
def compress(value):
    restored=original(value)
    if restored is None:return value
    b,o=restored
    if o.get("_radar_inactive_compact_v")==1:return value
    enc={"_radar_raw_v":1,"_radar_raw_gzip":base64.b64encode(gzip.compress(b,mtime=0)).decode(),
         "_radar_raw_sha256":sha(b),**projection(o)}
    candidate=dump(enc)
    require(original(candidate)==(b,o),"Lossless compression differs")
    # Existing envelopes may omit seller projection. Repair them even if
    # a small increase is necessary; never discard original information.
    before=json.loads(value)
    if before.get("_radar_raw_v")==1 and any(before.get(k)!=enc.get(k) for k in ("account_id","account_parameters")):
        return candidate
    return candidate if len(candidate.encode())<len(value.encode()) else value
def compact_inactive(value):
    restored=original(value)
    if restored is None:return value
    b,o=restored
    if o.get("_radar_inactive_compact_v")==1:return value
    result=dump({"_radar_inactive_compact_v":1,"_radar_original_sha256":sha(b),**projection(o)})
    return result if len(result.encode())<len(value.encode()) else value
def cleanup(db,cut,market_compress=False):
    report={}
    db.execute("CREATE TEMP TABLE protected(profile_id TEXT PRIMARY KEY) WITHOUT ROWID")
    for t in REFS:
        db.execute("INSERT OR IGNORE INTO protected SELECT DISTINCT profile_id FROM "+t+" WHERE profile_id IS NOT NULL")
    report["profiles_deleted"]=db.execute("DELETE FROM kufar_profiles WHERE source='market_discovery' AND NOT EXISTS(SELECT 1 FROM protected p WHERE p.profile_id=kufar_profiles.profile_id)").rowcount
    # Last actual disappearance, not last changed observation; never shrink
    # an ad lacking an explicit disappearance event.
    db.execute("""CREATE TEMP TABLE inactive AS SELECT a.ad_id FROM kufar_ads_live a
        JOIN (SELECT ad_id,MAX(julianday(observed_at)) AS gone FROM kufar_bridge_events
              WHERE event_type='disappeared' GROUP BY ad_id) e ON e.ad_id=a.ad_id
        WHERE a.present=0 AND e.gone<=julianday(?,'-7 days')""",(cut,))
    db.execute("CREATE UNIQUE INDEX temp.inactive_key ON inactive(ad_id)")
    # Alert consumer cursor. Do not remove events or proposals it has not processed.
    cursor=db.execute("SELECT value FROM service_state WHERE key='price_alerts_last_checked'").fetchone()
    require(cursor is not None and db.execute("SELECT julianday(?) IS NOT NULL",(cursor[0],)).fetchone()[0],"Missing alert cursor")
    since=cursor[0]
    for table,stamp,group in (("bir_scans","checked_at","house"),("kufar_import_scans","observed_at","profile_id")):
        # Keep latest success AND latest check per group, regardless of age.
        db.execute("CREATE TEMP TABLE keep_scan(scan_id TEXT PRIMARY KEY) WITHOUT ROWID")
        for where in (""," WHERE status='ok'"):
            db.execute(f"""INSERT OR IGNORE INTO keep_scan SELECT scan_id FROM
                (SELECT scan_id,ROW_NUMBER() OVER(PARTITION BY {group}
                 ORDER BY julianday({stamp}) DESC,scan_id DESC) n FROM {table}{where}) WHERE n=1""")
        report[table+"_deleted"]=db.execute(f"""DELETE FROM {table}
          WHERE NOT EXISTS(SELECT 1 FROM keep_scan k WHERE k.scan_id={table}.scan_id)
          AND ((status='ok' AND julianday({stamp})<julianday(?,'-7 days'))
          OR (status='rejected' AND julianday({stamp})<julianday(?,'-30 days')))""",(cut,cut)).rowcount
        db.execute("DROP TABLE keep_scan")
    report["proposals_deleted"]=db.execute("""DELETE FROM kufar_match_proposals
        WHERE ad_id IN (SELECT ad_id FROM inactive)
        AND julianday(computed_at)<=julianday(?)""",(since,)).rowcount
    report["kufar_byn_events_deleted"]=db.execute("""DELETE FROM kufar_bridge_events
        WHERE event_type='field_changed' AND field='price_byn'
        AND julianday(observed_at)<=julianday(?)""",(since,)).rowcount
    # Bir code skips detail fields ending BYN. Limit historical removal to
    # price-related fields, not other potential currency-named attributes.
    report["bir_byn_events_deleted"]=db.execute("""DELETE FROM bir_events WHERE event_type='detail_changed'
        AND lower(field) LIKE '%byn' AND (lower(field) LIKE '%cena%' OR lower(field) LIKE '%price%')
        AND julianday(observed_at)<=julianday(?)""",(since,)).rowcount
    stats={"inactive_cards":0,"inactive_saved_bytes":0,"market_cards":0,"market_saved_bytes":0}
    for tag,query,transform in (
        ("inactive","SELECT a.ad_id,a.raw_json FROM kufar_ads_live a JOIN inactive i ON i.ad_id=a.ad_id",compact_inactive),
        ("market","SELECT a.ad_id,a.raw_json FROM kufar_ads_live a JOIN kufar_profiles p ON p.profile_id=a.profile_id WHERE p.source='market_discovery' AND a.present=1",compress)):
        if tag=="market" and not market_compress:continue
        # Materialize only IDs; keyset traversal avoids modifying an active SELECT cursor.
        ids=[r[0] for r in db.execute(query.replace("a.ad_id,a.raw_json","a.ad_id"))]
        for ad in ids:
            value=db.execute("SELECT raw_json FROM kufar_ads_live WHERE ad_id=?",(ad,)).fetchone()[0]
            new=transform(value)
            if new==value:continue
            if tag=="market":require(original(new)==original(value),"Market card lost bytes")
            require(db.execute("UPDATE kufar_ads_live SET raw_json=? WHERE ad_id=? AND raw_json=?",(new,ad,value)).rowcount==1,"Concurrent/filtered update")
            stats[tag+"_cards"]+=1
            stats[tag+"_saved_bytes"]+=len(value.encode())-len(new.encode())
    report.update(stats)
    db.commit()
    return report
def main():
    import argparse
    from rehearsal.stage27.recover_windows import ROOT,load_private_key
    from rehearsal.stage27.verify import database_fingerprint
    parser=argparse.ArgumentParser()
    parser.add_argument("--market-compress",action="store_true")
    args=parser.parse_args()
    source=ROOT/"bir-stage29-compact-recovery-49397214861"
    manifest=(source/"manifest.json").read_bytes()
    m=json.loads(manifest);item=next(x for x in m["files"] if x["name"]=="baseline.krb")
    blob=(source/"baseline.krb").read_bytes();require(sha(blob)==item["sha256"],"Source digest differs")
    private=load_private_key()
    head,payload=recover(blob,private)
    raw=gzip.decompress(payload);require(sha(raw)==head["file_sha256"]==item["metadata"]["file_sha256"],"Source image differs")
    cut=head["export_finished_at"]
    out=ROOT/("stage29-retention-candidate"+("-market" if args.market_compress else ""))
    require(not out.exists(),"Candidate exists; refusing overwrite")
    recipients=json.loads(Path("rehearsal/stage27/recipients.json").read_text())["recipients"]
    require(shutil.disk_usage(ROOT).free>1500000000,"Insufficient local disk")
    with tempfile.TemporaryDirectory(prefix="retention-",dir=ROOT) as temp:
        p=Path(temp)/"candidate.sqlite";p.write_bytes(raw);before_bytes=len(raw);del raw,payload,blob
        with contextlib.closing(sqlite3.connect(str(p))) as db:
            before=database_fingerprint(db)
            require(sha(canonical(before))==head["fingerprint"],"Source fingerprint differs")
            report=cleanup(db,cut,args.market_compress)
            db.execute("VACUUM")
            after=database_fingerprint(db)
            require(before["schema_sha256"]==after["schema_sha256"] and before["sequences"]==after["sequences"],"Schema or sequences changed")
            changed={"kufar_profiles","kufar_ads_live","kufar_import_scans","bir_scans","kufar_match_proposals","bir_events","kufar_bridge_events"}
            for t in before["tables"]:
                if t not in changed:require(before["tables"][t]==after["tables"][t],"Unrelated table changed: "+t)
            require(before["tables"]["kufar_ads_live"]["rows"]==after["tables"]["kufar_ads_live"]["rows"],"Ad lost")
            report.update(before_bytes=before_bytes,after_bytes=p.stat().st_size,
                          before_rows=before["rows"],after_rows=after["rows"],cut=cut,
                          source_fingerprint=head["fingerprint"],candidate_fingerprint=sha(canonical(after)),
                          schema_and_sequences_unchanged=True,integrity="ok",cloudflare_writes=0,
                          authorized_to_activate=False)
        raw=p.read_bytes()
        enc,h=seal(gzip.compress(raw,compresslevel=5),{"kind":"retention-candidate","file_sha256":sha(raw),"report":report},recipients)
        hh,pp=recover(enc,private)
        require(hh==h and gzip.decompress(pp)==raw,"Encrypted candidate restore differs")
        dest=Path(temp)/"verified";dest.mkdir()
        (dest/"candidate.krb").write_bytes(enc)
        (dest/"report.json").write_bytes(canonical({**report,"ciphertext_sha256":sha(enc),"encrypted_restore_verified":True}))
        dest.rename(out)
    print("RETENTION_CANDIDATE",json.dumps(report,sort_keys=True),flush=True)
if __name__=="__main__":main()
