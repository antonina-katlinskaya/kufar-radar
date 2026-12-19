"""Complete the two already-started manifest parts, in the isolated candidate only."""
import gzip, hashlib, itertools, json, os, tempfile
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b

b.WRITE_BUDGET=16000
b.READ_BUDGET=40000

def read_prefix(table, keys, fields, expected):
    assert len(keys)==1 and keys[0] in ("rowid","_rowid_","oid")
    aliases=[f"c{i}" for i in range(len(fields))]
    assert fields[0]==keys[0]
    base="SELECT "+",".join(b.plan.q(c)+" AS "+b.plan.q(a) for c,a in zip(fields,aliases))+" FROM "+b.plan.q(table)
    seen=0; read=0; prev=None
    while seen<len(expected):
        where="" if prev is None else " WHERE "+b.plan.q(keys[0])+">?"
        res=b.query(base+where+" ORDER BY "+b.plan.q(keys[0])+" LIMIT 20",() if prev is None else (prev,))
        rows=[tuple(r[a] for a in aliases) for r in res["results"]]
        assert rows and rows==expected[seen:seen+len(rows)],"Mismatch "+table
        seen+=len(rows);prev=rows[-1][0]
        read+=res["meta"]["rows_read"]
    assert seen==len(expected)
    count=b.query("SELECT COUNT(*) AS n FROM "+b.plan.q(table))["results"][0]["n"]
    assert count==seen
    return read

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    raw=Path("backup/bir-backup.enc").read_bytes()
    manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    target=b.api();assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME
    with tempfile.TemporaryDirectory() as tmp:
        source=b.plan.sqlite.connect(str(Path(tmp)/"source.sqlite"))
        source.executescript(dump.decode());del dump
        assert source.execute("PRAGMA integrity_check").fetchone()==("ok",)
        _,_,_,objects,_=b.prepare(source,manifest)
        prepared=[]
        for table in b.TARGET_TABLES:
            fields,keys,fingerprints,nidx=b.plan.shape(source,table)
            part=next(p for p in manifest["parts"] if p["stage"]=="data" and p["table"]==table)
            prefix="INSERT INTO "+b.plan.q(table)+"("+",".join(map(b.plan.q,fields))+") VALUES("
            lines=[prefix+",".join(b.plan.literal(v) for v in row)+")" for row in itertools.islice(b.plan.ordered(source,table,fields,keys),part["rows"])]
            assert len(lines)==part["rows"] and b.sha(b.sql_bytes(lines))==part["sha256"]
            expected=list(itertools.islice(b.plan.ordered(source,table,fingerprints,keys),part["rows"]))
            prepared.append((table,keys,fingerprints,part,lines,expected,nidx))
        source.close()
    actual={(r["type"],r["name"],r["tbl_name"]) for r in b.query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]}
    assert actual==objects,"Candidate schema inventory changed"
    if not b.quota():
        print("EXTEND_QUOTA_STOP",flush=True);return
    ledger=b.query("SELECT * FROM bir_compact_copy_progress ORDER BY part_id")["results"]
    assert len(ledger)==2
    by_table={r["table_name"]:r for r in ledger}
    statements=[];model=0;before={};after={};verified_reads=0
    for table,keys,fingerprints,part,lines,expected,nidx in prepared:
        r=by_table[table];loaded=r["loaded_rows"]
        assert r["part_id"]==part["part"] and r["part_sha256"]==part["sha256"] and r["total_rows"]==part["rows"] and r["source_sha256"]==b.SOURCE_HASH
        assert loaded in (b.N,part["rows"])
        assert r["prefix_sha256"]==b.sha(b.sql_bytes(lines[:loaded]))
        verified_reads+=read_prefix(table,keys,fingerprints,expected[:loaded])
        before[table]=loaded;after[table]=part["rows"]
        if loaded<part["rows"]:
            statements.extend(lines[loaded:])
            statements.append("UPDATE bir_compact_copy_progress SET loaded_rows="+str(part["rows"])+",prefix_sha256=part_sha256 WHERE part_id="+str(part["part"])+" AND loaded_rows="+str(loaded))
            model+=(part["rows"]-loaded)*(nidx+1)+1
    assert model<=b.WRITE_BUDGET
    if not statements:
        print("EXTEND_ALREADY_VERIFIED",json.dumps(after),flush=True);return
    assert all(len((s+";").encode())<=b.plan.MAX_SQL_BYTES for s in statements)
    # Preflight again immediately before the only mutation.
    if not b.quota():
        print("EXTEND_QUOTA_STOP",flush=True);return
    print("EXTEND_START",json.dumps({"before":before,"after":after,"model":model}),flush=True)
    meta=b.import_native(b.sql_bytes(statements))
    print("EXTEND_META",json.dumps({k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")}),flush=True)
    assert meta["rows_written"]<=b.WRITE_BUDGET and meta["rows_read"]<=b.READ_BUDGET
    for table,keys,fingerprints,part,lines,expected,nidx in prepared:
        verified_reads+=read_prefix(table,keys,fingerprints,expected)
    final=b.query("SELECT * FROM bir_compact_copy_progress")["results"]
    assert len(final)==2 and all(r["loaded_rows"]==r["total_rows"] and r["prefix_sha256"]==r["part_sha256"] for r in final)
    report={"status":"first_two_manifest_parts_complete","before":before,"after":after,"native_import_meta":meta,"verification_reads":verified_reads,"candidate_size":b.api()["file_size"],"production_writes":0}
    print("EXTEND_VERIFIED",json.dumps(report),flush=True)
    Path("compact-extend-report.json").write_text(json.dumps(report,indent=2))

if __name__=="__main__":main()
