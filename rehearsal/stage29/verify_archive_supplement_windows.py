"""Restore the archive supplement with the existing independent Windows key."""
import contextlib,gzip,json,re,sqlite3,sys,tempfile
from pathlib import Path
from rehearsal.stage27.envelope import canonical,sha,recover
from rehearsal.stage27.verify import database_fingerprint,verify_packets
def verify_files(root,digest,key):
    raw=(root/"manifest.json").read_bytes()
    assert sha(raw)==digest
    m=json.loads(raw)
    assert m["type"]=="archive-supplement" and m["version"]==1
    assert m["previous_precut_manifest_sha256"]=="472285f0002b6937d850b8f044e9134b9c1c654765cf9b16a7d711021dd9a400"
    files={x["name"]:x for x in m["files"]}
    assert len(m["files"])==2 and set(files)=={"bir-raw-history-01.krb","packets.krb"}
    def opened(name):
        item=files[name];blob=(root/name).read_bytes()
        assert sha(blob)==item["sha256"] and len(blob)==item["bytes"]
        meta,payload=recover(blob,key)
        assert {k:v for k,v in meta.items() if k!="recipients"}==item["metadata"]
        for k in ("snapshot_kind","previous_precut_manifest_sha256","created_at"):assert meta[k]==m[k]
        return meta,gzip.decompress(payload)
    meta,raw=opened("packets.krb")
    assert meta["kind"]=="archive-supplement-packets"
    packets=[(r["metadata"],gzip.compress(canonical(r["packet"]))) for r in json.loads(raw)]
    _,by_hash,report=verify_packets(packets)
    assert report==m["packet_report"] and report["unique_payloads"]==3700 and report["packets"]==19
    meta,raw=opened("bir-raw-history-01.krb")
    assert meta["role"]=="bir-raw-history-01" and sha(raw)==meta["file_sha256"]
    with tempfile.TemporaryDirectory(prefix="archive-restore-",dir=root) as tmp:
        p=Path(tmp)/"archive.sqlite";p.write_bytes(raw)
        with contextlib.closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            fp=database_fingerprint(db)
            assert sha(canonical(fp))==meta["fingerprint"] and fp["rows"]==meta["rows"]
            assert set(fp["tables"])=={"raw_payloads"}
            found=set()
            for h,payload,n,t in db.execute("SELECT sha256,payload,payload_bytes,created_at FROM raw_payloads"):
                k=("bir-raw-history-01",h)
                assert sha(payload.encode())==h and len(payload.encode())==n and t and by_hash[k]==payload
                found.add(k)
            assert found==set(by_hash)
    return {"archive_rows":len(found),"archive_packets":report["packets"],"manifest_sha256":digest,"independent_key_verified":True,"cloudflare_api_used":False}
def main():
    from rehearsal.stage27 import recover_windows as win
    tag,digest=sys.argv[1:3]
    assert re.fullmatch(r"bir-archive-supplement-[0-9]+-[0-9]+",tag) and re.fullmatch(r"[a-f0-9]{64}",digest)
    root=win.ROOT/tag;root.mkdir(parents=True,exist_ok=True)
    win.BASE="https://github.com/antonina-katlinskaya/kufar-radar/releases/download/"+tag+"/"
    m=json.loads(win.download("manifest.json",root/"manifest.json",digest))
    assert {x["name"] for x in m["files"]}=={"bir-raw-history-01.krb","packets.krb"}
    for item in m["files"]:win.download(item["name"],root/item["name"],item["sha256"],item["bytes"])
    result=verify_files(root,digest,win.load_private_key())
    (root/"verification.json").write_text(json.dumps(result,indent=2))
    print("STAGE29_ARCHIVE_SUPPLEMENT_LOCAL "+json.dumps(result,sort_keys=True))
if __name__=="__main__":main()
