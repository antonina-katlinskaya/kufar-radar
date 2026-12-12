"""Convert permanent history backups to independent recovery envelopes.
Legacy releases are immutable input. New release contains only authenticated
ciphertext and aggregate manifests; no database writes or production changes.
"""
import base64, gzip, hashlib, json, os, re, subprocess, tempfile, urllib.request
from pathlib import Path
import pysqlite3 as sqlite
from .envelope import seal, legacy_decrypt, sha, canonical
from .verify import database_fingerprint, restore_sql, verify_packets, verify_payloads, q
from rehearsal.stage25.analytics import copy_table
from rehearsal.stage24.schema_additions import ADDITIONS

ROOT=Path("rehearsal/stage27")
RECIPIENTS=json.loads((ROOT/"recipients.json").read_text())["recipients"]
INVENTORY=json.loads((ROOT/"legacy_inventory.json").read_text())
ARCHIVE_EXPECTED={"rows":3500,"bytes":9542618,"manifest_sha256":"886cab3ff54cb87487d96751e5f5f124ff3d6a72bc7a3d8dd79a6ad146d927be","timestamps_sha256":"19cb46e1f8bb1e3e6349b65ca62d664a5c986bd920a4f47f21b3a73ac69da59a"}
TAG="bir-recovery-stage27-2026-12-12"
REPO=os.environ["GITHUB_REPOSITORY"]
TOKEN=os.environ.pop("CF_D1_API_TOKEN")
ACCOUNT=os.environ.pop("CF_ACCOUNT_ID")
assert len(TOKEN)>=24 and ACCOUNT
assert REPO=="antonina-katlinskaya/kufar-radar"
def gh(*args):
    return subprocess.check_output(["gh",*args,"-R",REPO],text=True).strip()
def fingerprint_hash(fp):return sha(canonical(fp))
def load_meta():
    # Keyset pagination, SELECT only, with no raw payloads fetched from D1.
    # The actual data are recovered from permanent encrypted packets.
    rows=[];cursor=""
    url=f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/d1/database/fdb1168b-6b59-4c78-8986-8b1b68c36929/query"
    reads=0
    while True:
        body={"sql":"SELECT sha256,payload_bytes,created_at FROM raw_payloads WHERE sha256>? ORDER BY sha256 LIMIT 75","params":[cursor]}
        req=urllib.request.Request(url,data=json.dumps(body).encode(),headers={"Content-Type":"application/json","Authorization":"Bearer "+TOKEN},method="POST")
        with urllib.request.urlopen(req,timeout=60) as res:r=json.load(res)
        assert r["success"] and r["result"][0]["success"]
        result=r["result"][0];meta=result["meta"]
        assert meta.get("rows_written",0)==0 and not meta.get("changed_db",False)
        reads+=meta["rows_read"]
        part=result["results"];rows.extend(part)
        if len(part)<75:break
        assert part[-1]["sha256"]>cursor
        cursor=part[-1]["sha256"]
    assert len({x["sha256"] for x in rows})==len(rows)
    check={"rows":len(rows),"bytes":sum(x["payload_bytes"] for x in rows),"manifest_sha256":sha("".join(f"{x['sha256']}:{x['payload_bytes']}\n" for x in rows).encode()),"timestamps_sha256":sha("".join(f"{x['sha256']}:{x['payload_bytes']}:{x['created_at']}\n" for x in rows).encode())}
    assert check==ARCHIVE_EXPECTED, "Archive metadata changed; do not claim exact offline recovery"
    return rows,reads
def write_envelope(out,name,payload,metadata,manifest):
    blob,header=seal(payload,metadata,RECIPIENTS)
    path=out/name;path.write_bytes(blob)
    manifest.append({"name":name,"bytes":len(blob),"sha256":sha(blob),"metadata":{k:v for k,v in header.items() if k!="recipients"}})
def sqlite_envelope(out,name,path,metadata,manifest):
    db=sqlite.connect(str(path));fp=database_fingerprint(db);db.close()
    raw=path.read_bytes()
    write_envelope(out,name,gzip.compress(raw,compresslevel=5),{**metadata,"format":"sqlite3-file-gzip","file_sha256":sha(raw),"fingerprint_sha256":fingerprint_hash(fp),"rows":fp["rows"],"table_count":len(fp["tables"])},manifest)
    return fp
def copy_split(source,work,out,manifest):
    tables=[r[0] for r in source.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    groups={"bir":[n for n in tables if n.startswith("bir_")],"ads":["kufar_ads_live","kufar_bridge_events"],"bridge":[n for n in tables if n.startswith("kufar_") and n not in ("kufar_ads_live","kufar_bridge_events")],"shared":[n for n in tables if not n.startswith(("bir_","kufar_"))]}
    assert sorted(sum(groups.values(),[]))==tables
    full=database_fingerprint(source);views=dict(source.execute("SELECT name,sql FROM sqlite_schema WHERE type='view'"))
    roles={};total=0
    for role,ts in groups.items():
        path=work/(role+".sqlite");db=sqlite.connect(str(path))
        for table in ts:
            copy_table(source,db,table)
            for sql, in source.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=?",(table,)):db.execute(sql)
        for n,seq in full["sequences"].items():
            if n in ts:
                db.execute("DELETE FROM sqlite_sequence WHERE name=?",(n,))
                db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",(n,seq))
        if role=="bir" and "bir_current_residential" in views:db.execute(views["bir_current_residential"])
        for ddl in ADDITIONS.get(role,()):db.execute(ddl)
        db.commit()
        fp=database_fingerprint(db)
        for table in ts:assert fp["tables"][table]==full["tables"][table],table
        for n,seq in full["sequences"].items():
            if n in ts:assert fp["sequences"][n]==seq
        db.close()
        sqlite_envelope(out,f"split-{role}.krb",path,{"kind":"split-sqlite","role":role},manifest)
        roles[role]={"tables":ts,"fingerprint_sha256":fingerprint_hash(fp),"rows":fp["rows"]};total+=fp["rows"]
    assert total==full["rows"],"Extra nonempty split state; fixture not pristine"
    layout={"groups":groups,"views":views,"source_fingerprint_sha256":fingerprint_hash(full),"roles":roles,"source_sequences":full["sequences"]}
    write_envelope(out,"split-layout.krb",gzip.compress(canonical(layout)),{"kind":"split-layout","format":"json-gzip"},manifest)
    # Test that nonempty cross-database recovery state is not omitted from a
    # future backup. Operate on isolated copies only, never on a published DB.
    a=sqlite.connect(str(work/"ads.sqlite"));b=sqlite.connect(str(work/"bridge.sqlite"))
    a.execute("INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?)",("stage27-pending","2026-12-12T00:00:00Z",'{"fixture":true}'))
    b.execute("INSERT INTO proposal_applied_versions(ad_id,version) VALUES(?,?)",("stage27-applied","2026-12-12T00:00:00Z"))
    for d,role in ((a,"ads"),(b,"bridge")):
        d.commit();expected=database_fingerprint(d)
        clone=sqlite.connect(str(work/(role+"-restart.sqlite")))
        d.backup(clone);assert database_fingerprint(clone)==expected
        clone.close();d.close()
    return {"rows":total,"roles":roles,"views":len(views),"nonempty_queue_recovered":True}

def main():
    with tempfile.TemporaryDirectory() as temp:
        work=Path(temp);legacy=work/"legacy";legacy.mkdir();out=work/"sealed";out.mkdir()
        # Pull all pinned legacy assets by name. Verify exact ciphertext bytes.
        for tag in sorted({x["tag"] for x in INVENTORY}):
            d=legacy/tag;d.mkdir()
            gh("release","download",tag,"-p","*.enc","-D",str(d))
        manifest=[];packets=[];snapshots=[];latest_path=None
        for item in INVENTORY:
            raw=(legacy/item["tag"]/item["name"]).read_bytes()
            assert len(raw)==item["bytes"] and sha(raw)==item["sha256"]
            kind,compressed=legacy_decrypt(raw,TOKEN)
            meta={"kind":kind,"legacy_tag":item["tag"],"legacy_name":item["name"],"legacy_sha256":item["sha256"],"format":"sql-gzip" if kind=="history-sql" else "json-gzip"}
            if kind=="payload-packet":packets.append((meta,compressed))
            else:snapshots.append((meta,compressed))
        by_asset,by_hash,packet_report=verify_packets(packets)
        expected={k:v for k,v in ARCHIVE_EXPECTED.items() if k!="timestamps_sha256"}
        assert packet_report["archives"]["bir-raw-history-01"]==expected
        for meta,compressed in packets:
            write_envelope(out,"rekeyed-"+meta["legacy_name"]+".krb",compressed,meta,manifest)
        snapshot_reports=[]
        for i,(meta,compressed) in enumerate(sorted(snapshots,key=lambda x:x[0]["legacy_name"])):
            path=work/f"history-{i}.sqlite"
            db=restore_sql(compressed,path,sqlite);fp=database_fingerprint(db)
            payload_report=verify_payloads(db,by_asset,by_hash)
            db.close()
            metadata={**meta,"fingerprint_sha256":fingerprint_hash(fp),"rows":fp["rows"],"table_count":len(fp["tables"]),"payloads":payload_report}
            write_envelope(out,"rekeyed-"+meta["legacy_name"]+".krb",compressed,metadata,manifest)
            snapshot_reports.append({"name":meta["legacy_name"],"rows":fp["rows"],"tables":len(fp["tables"]),"payloads":payload_report})
            if latest_path is not None:latest_path.unlink()
            latest_path=path
        assert latest_path is not None
        # Exact reconstruction of the existing archive, including timestamps.
        archive_meta,read_count=load_meta()
        archive_path=work/"raw-archive.sqlite"
        a=sqlite.connect(str(archive_path))
        a.execute("CREATE TABLE raw_payloads (sha256 TEXT PRIMARY KEY, payload TEXT NOT NULL, payload_bytes INTEGER NOT NULL, created_at TEXT NOT NULL) WITHOUT ROWID")
        for r in archive_meta:
            payload=by_hash[("bir-raw-history-01",r["sha256"])]
            assert sha(payload.encode())==r["sha256"] and len(payload.encode())==r["payload_bytes"]
            a.execute("INSERT INTO raw_payloads VALUES(?,?,?,?)",(r["sha256"],payload,r["payload_bytes"],r["created_at"]))
        a.commit();a.close()
        sqlite_envelope(out,"raw-archive-01.krb",archive_path,{"kind":"archive-sqlite","archive":"bir-raw-history-01","archive_manifest":ARCHIVE_EXPECTED},manifest)
        latest=sqlite.connect(str(latest_path))
        split=copy_split(latest,work,out,manifest)
        latest.close()
        assert len(manifest)==len(INVENTORY)+6 # four split roles + layout + archive
        report={"version":2,"release":TAG,"legacy_assets":len(INVENTORY),"history_snapshots":snapshot_reports,"archive_packets":packet_report,"archive_exact_metadata":ARCHIVE_EXPECTED,"split":split,"archive_metadata_rows_read":read_count,"production_writes":0,"files":manifest}
        (out/"manifest.json").write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
        # No private key, credential, dump or source JSON is ever published.
        # Release tag is isolated from main and from legacy backup tags.
        exists=subprocess.run(["gh","release","view",TAG,"-R",REPO],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
        if not exists:
            gh("release","create",TAG,"--target",os.environ["GITHUB_SHA"],"--title","Independent Bir recovery checkpoint (stage 27)","--notes","Authenticated ciphertext only. Two independent recovery keys. No deployment or production database modifications.","--latest=false","--prerelease")
        assets=json.loads(gh("release","view",TAG,"--json","assets"))["assets"]
        existing={x["name"]:x for x in assets}
        # Never overwrite existing assets: random encryption nonces mean a
        # repeated run must use a fresh release tag or compare prior manifest.
        if existing:raise RuntimeError("Release already contains assets; inspect it, do not overwrite")
        for path in sorted(out.iterdir(),key=lambda p:p.name=="manifest.json"):
            gh("release","upload",TAG,str(path))
        with tempfile.TemporaryDirectory() as rb:
            gh("release","download",TAG,"-p","*.krb","-D",rb)
            gh("release","download",TAG,"-p","manifest.json","-D",rb)
            assert Path(rb,"manifest.json").read_bytes()==(out/"manifest.json").read_bytes()
            for item in manifest:
                raw=Path(rb,item["name"]).read_bytes()
                assert len(raw)==item["bytes"] and sha(raw)==item["sha256"]
        print("STAGE27_PUBLISHED "+json.dumps({k:v for k,v in report.items() if k!="files"},ensure_ascii=False,sort_keys=True),flush=True)
        print("STAGE27_ENCRYPTED_FILES "+json.dumps({"files":len(manifest),"bytes":sum(x["bytes"] for x in manifest),"manifest_sha256":sha((out/"manifest.json").read_bytes()),"readback_verified":True}),flush=True)
if __name__=="__main__":main()
