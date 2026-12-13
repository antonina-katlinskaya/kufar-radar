"""Restore a freshly published pre-cut checkpoint on the existing Windows key holder.
Only verified ciphertext is retained. No Cloudflare credentials or calls.
"""
import contextlib,gzip,json,re,shutil,sqlite3,sys,tempfile
from pathlib import Path
from rehearsal.stage27 import recover_windows as win
from rehearsal.stage27.envelope import recover,sha,canonical
from rehearsal.stage27.verify import database_fingerprint,verify_packets,verify_payloads,unistr
def main():
    tag,digest=sys.argv[1:3]
    assert re.fullmatch(r"bir-precut-recovery-[0-9]+-[0-9]+",tag) and re.fullmatch(r"[a-f0-9]{64}",digest)
    win.BASE="https://github.com/antonina-katlinskaya/kufar-radar/releases/download/"+tag+"/"
    root=win.ROOT/tag;root.mkdir(parents=True,exist_ok=True)
    assert shutil.disk_usage(root).free>1_500_000_000
    m=json.loads(win.download("manifest.json",root/"manifest.json",digest))
    assert m["type"]=="precut-recovery" and m["version"]==1 and m["snapshot_kind"]=="precut-unsealed"
    files={x["name"]:x for x in m["files"]}
    assert set(files)=={"baseline.krb","bir-raw-history-01.krb","packets.krb"} and len(m["files"])==3
    key=win.load_private_key()
    def opened(name):
        item=files[name]
        blob=win.download(name,root/name,item["sha256"],item["bytes"])
        meta,payload=recover(blob,key)
        assert {k:v for k,v in meta.items() if k!="recipients"}==item["metadata"]
        for k in ("snapshot_kind","export_started_at","export_finished_at"):assert meta[k]==m[k]
        return meta,gzip.decompress(payload)
    _,pack=opened("packets.krb")
    packets=[(r["metadata"],gzip.compress(canonical(r["packet"]))) for r in json.loads(pack)]
    by_asset,by_hash,report=verify_packets(packets)
    assert report==m["packet_report"]
    with tempfile.TemporaryDirectory(prefix="precut-restore-",dir=win.ROOT) as temp:
        reports={}
        for name in ("baseline.krb","bir-raw-history-01.krb"):
            meta,raw=opened(name)
            assert sha(raw)==meta["file_sha256"]
            path=Path(temp)/(meta["role"]+".sqlite");path.write_bytes(raw)
            del raw
            with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                db.create_function("unistr",1,unistr,deterministic=True)
                fp=database_fingerprint(db);assert sha(canonical(fp))==meta["fingerprint"] and fp["rows"]==meta["rows"]
                if meta["role"]=="baseline":
                    assert sha(canonical(fp))==m["source_fingerprint"] and fp["rows"]==m["source_rows"] and len(fp["tables"])==m["source_tables"]
                    assert db.execute("SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'").fetchone()[0]==m["latest_successful_bir_scan"]
                    raw_report=verify_payloads(db,by_asset,by_hash);assert raw_report["references"]==m["archive_refs"]
                else:
                    found=set()
                    for h,p,n,t in db.execute("SELECT sha256,payload,payload_bytes,created_at FROM raw_payloads"):
                        assert sha(p.encode())==h and len(p.encode())==n and t and p==by_hash[(meta["role"],h)]
                        found.add((meta["role"],h))
                    assert found==set(by_hash)
                reports[meta["role"]]=fp["rows"]
    result={"tag":tag,"manifest_sha256":digest,"restored_rows":reports["baseline"],"archive_rows":reports["bir-raw-history-01"],"archive_packets":report["packets"],"ciphertext_files":3,"independent_key_verified":True,"cloudflare_api_used":False,"latest_successful_bir_scan":m["latest_successful_bir_scan"]}
    (root/"verification.json").write_text(json.dumps(result,indent=2))
    print("STAGE29_PRECUT_LOCAL "+json.dumps(result,sort_keys=True),flush=True)
if __name__=="__main__":main()
