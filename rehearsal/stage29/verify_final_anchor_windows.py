"""Independent final-anchor verification; ciphertext only persists on Windows.

The pinned manifest is supplied separately. No Cloudflare access or token.
Also exercised against an isolated final anchor in GitHub tests.
"""
import contextlib,gzip,hashlib,json,re,sqlite3,sys,tempfile
from pathlib import Path
from rehearsal.stage27.envelope import canonical,sha,recover
from rehearsal.stage27.verify import database_fingerprint,verify_packets,verify_payloads,original_json,projection,unistr
from rehearsal.stage29.baseline_freeze import verify as verify_seal
ORIGINAL={"bir_events","bir_excluded","bir_objects","bir_scans","kufar_ads_live","kufar_bridge_events","kufar_bridge_seen_state","kufar_bridge_state","kufar_employee_profile_map","kufar_import_scans","kufar_match_proposals","kufar_price_alert_queue","kufar_price_alert_state","kufar_profile_cycle_seen","kufar_profiles","kufar_reference_snapshot","service_state"}
NAMES={"baseline.krb","bir-raw-history-01.krb","packets.krb"}
class ReadDB:
    def __init__(self,db):self.db=db
    def query(self,sql):
        if not sql.startswith("SELECT "):raise ValueError("Read only")
        cur=self.db.execute(sql)
        cols=[v[0] for v in cur.description]
        return [dict(zip(cols,r)) for r in cur]
def checked_manifest(root,digest):
    assert re.fullmatch(r"[0-9a-f]{64}",digest)
    raw=(root/"manifest.json").read_bytes()
    assert sha(raw)==digest
    m=json.loads(raw)
    assert m["version"]==1 and m["type"]=="sparse-anchor"
    assert len(m["files"])==3 and {x["name"] for x in m["files"]}==NAMES
    assert all(m["config"][k]==m[k] for k in ("cut_id","epoch","schema_digest"))
    assert m["config"]["version"]==1 and set(m["config"]["bindings"])=={"baseline","bir","ads","bridge","shared"}
    return m
def verify_files(root,digest,key):
    root=Path(root);m=checked_manifest(root,digest)
    idx=(root/"archive-index.json").read_bytes()
    assert sha(idx)==m["archive_index_sha256"]
    files={x["name"]:x for x in m["files"]}
    def opened(name):
        item=files[name];blob=(root/name).read_bytes()
        assert len(blob)==item["bytes"] and sha(blob)==item["sha256"]
        meta,payload=recover(blob,key)
        assert {k:v for k,v in meta.items() if k!="recipients"}==item["metadata"]
        assert all(meta[k]==m[k] for k in ("cut_id","epoch","schema_digest"))
        return meta,gzip.decompress(payload)
    head,raw=opened("packets.krb")
    assert head["kind"]=="sparse-archive-packets"
    packets=[(r["metadata"],gzip.compress(canonical(r["packet"]))) for r in json.loads(raw)]
    by_asset,by_hash,report=verify_packets(packets)
    assert report==m["packet_report"]
    index={}
    for (tag,asset,packet_digest),(archive,records) in by_asset.items():
        for (ad,h),obj in records.items():
            index[sha(canonical([archive,tag,asset,packet_digest,ad,h]))]=sha(canonical(projection(obj)))
    assert canonical(index)==idx
    rows={}
    with tempfile.TemporaryDirectory(prefix="final-anchor-restore-",dir=root) as tmp:
        for name in ("baseline.krb","bir-raw-history-01.krb"):
            meta,raw=opened(name)
            role=meta["role"]
            assert name==role+".krb" and meta["kind"]=="sparse-sqlite" and sha(raw)==meta["file_sha256"]
            path=Path(tmp)/(role+".sqlite");path.write_bytes(raw);del raw
            with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                db.create_function("unistr",1,unistr,deterministic=True)
                fp=database_fingerprint(db)
                assert sha(canonical(fp))==meta["fingerprint"] and fp["rows"]==meta["rows"]
                if role=="baseline":
                    reader=ReadDB(db);seal=verify_seal(reader,ORIGINAL)
                    assert len(seal)==1 and seal[0]["cut_id"]==m["cut_id"]
                    schema=reader.query("SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' AND name<>'_cf_KV' ORDER BY type,name")
                    original=[r for r in schema if r["tbl_name"] in ORIGINAL and not r["name"].startswith("stage29_")]
                    seq=reader.query("SELECT name,seq FROM sqlite_sequence ORDER BY name")
                    expected=hashlib.sha256(json.dumps({"schema":original,"sequences":seq},ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
                    assert expected==m["schema_digest"]
                    refs=verify_payloads(db,by_asset,by_hash)["references"]
                    assert refs==m["archive_refs"]
                else:
                    found=set()
                    assert set(fp["tables"])=={"raw_payloads"}
                    for h,p,n,t in db.execute("SELECT sha256,payload,payload_bytes,created_at FROM raw_payloads"):
                        assert sha(p.encode())==h and len(p.encode())==n and t and p==by_hash[(role,h)]
                        original_json(p);found.add((role,h))
                    assert found==set(by_hash)
                rows[role]=fp["rows"]
    return {"anchor_sha256":digest,"cut_id":m["cut_id"],"baseline_rows":rows["baseline"],"archive_rows":rows["bir-raw-history-01"],"archive_packets":report["packets"],"archive_refs":m["archive_refs"],"ciphertext_files":3,"seal_verified":True,"independent_key_verified":True,"cloudflare_api_used":False}
def main():
    from rehearsal.stage27 import recover_windows as win
    import shutil
    tag,digest=sys.argv[1:3]
    assert re.fullmatch(r"bir-overlay-anchor-[0-9]+-[0-9]+",tag)
    win.BASE="https://github.com/antonina-katlinskaya/kufar-radar/releases/download/"+tag+"/"
    root=win.ROOT/tag;root.mkdir(parents=True,exist_ok=True)
    assert shutil.disk_usage(root).free>1_500_000_000
    win.download("manifest.json",root/"manifest.json",digest)
    m=checked_manifest(root,digest)
    win.download("archive-index.json",root/"archive-index.json",m["archive_index_sha256"])
    for item in m["files"]:
        win.download(item["name"],root/item["name"],item["sha256"],item["bytes"])
    report=verify_files(root,digest,win.load_private_key())
    report["tag"]=tag
    (root/"verification.json").write_text(json.dumps(report,indent=2))
    print("STAGE29_FINAL_ANCHOR_LOCAL "+json.dumps(report,sort_keys=True),flush=True)
if __name__=="__main__":main()
