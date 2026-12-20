"""Append bounded, verified manifest parts to the isolated candidate.
A pending ledger hash is written atomically with data; no subsequent part is
loaded until its exact row values have been verified and its hash confirmed.
Never writes to production; never installs triggers or switches bindings.
"""
import gzip, hashlib, itertools, json, os, tempfile
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
from bir_profile_archive_pilot import ARCHIVE_OBJECTS,verify_archive_inventory
from bir_profile_bucket_batch import BUCKET_OBJECTS,verify_bucket_inventory

MAX_PARTS=int(os.environ.get('COMPACT_MAX_PARTS','1'))
assert MAX_PARTS in (1,2)
b.WRITE_BUDGET=9000*MAX_PARTS
b.READ_BUDGET=40000
TABLE="kufar_ads_live"
PENDING="pending:"
COLS=("part_id","table_name","part_sha256","prefix_sha256","loaded_rows","total_rows","source_sha256")

def descriptor(part, pending=False):
    return (part["part"],part["table"],part["sha256"],(PENDING if pending else "")+part["sha256"],part["rows"],part["rows"],b.SOURCE_HASH)

def ledger_row(r):
    return tuple(r[k] for k in COLS)

def read_ledger():
    return [ledger_row(r) for r in b.query("SELECT "+",".join(COLS)+" FROM bir_compact_copy_progress ORDER BY part_id")["results"]]

def validate_ledger(rows,parts,tables):
    byid={p["part"]:p for p in parts}
    assert len(rows)==len({r[0] for r in rows})
    sums={t:0 for t in tables}
    for r in rows:
        p=byid[r[0]]
        assert r in (descriptor(p),descriptor(p,True)), "Unexpected or partial ledger"
        sums[p["table"]]+=p["rows"]
    # Require gap-free prefixes per table, including pending entries.
    done={r[0] for r in rows}
    for t in tables:
        ids=[p["part"] for p in parts if p["table"]==t]
        loaded=[i for i in ids if i in done]
        assert loaded==ids[:len(loaded)], "Noncontiguous ledger"
    return sums

def prepare_parts(source,parts,selection,table):
    fields,keys,fingerprints,nidx=b.plan.shape(source,table)
    assert len(keys)==1 and keys[0] in ("rowid","_rowid_","oid") and fingerprints[0]==keys[0]
    prefix="INSERT INTO "+b.plan.q(table)+"("+",".join(map(b.plan.q,fields))+") VALUES("
    # Consume the stable row stream once in exact manifest order. Only regenerate selected SQL.
    writable=b.plan.ordered(source,table,fields,keys)
    full=b.plan.ordered(source,table,fingerprints,keys)
    result={}
    for p in parts:
        if p["table"]!=table: continue
        w=list(itertools.islice(writable,p["rows"]))
        f=list(itertools.islice(full,p["rows"]))
        if p["part"] in selection:
            lines=[prefix+",".join(b.plan.literal(v) for v in row)+")" for row in w]
            assert len(lines)==len(f)==p["rows"]
            assert b.sha(b.sql_bytes(lines))==p["sha256"]
            assert p["estimated_row_and_index_writes"]==len(lines)*(1+nidx)
            assert all(len((s+";").encode())<=b.plan.MAX_SQL_BYTES for s in lines)
            result[p["part"]]=(p,fields,keys,fingerprints,lines,f)
        if len(result)==len(selection):break
    assert set(result)==set(selection)
    return result

def verify_part(part):
    p,_,keys,fields,_,expected=part
    q=b.plan.q; key=q(keys[0])
    aliases=[f"c{i}" for i in range(len(fields))]
    select="SELECT "+",".join(q(c)+" AS "+q(a) for c,a in zip(fields,aliases))+" FROM "+q(p["table"])
    first,last=expected[0][0],expected[-1][0]
    got=[];read=0;prev=None
    while len(got)<len(expected):
        where=f" WHERE {key}>=? AND {key}<=?" if prev is None else f" WHERE {key}>? AND {key}<=?"
        result=b.query(select+where+" ORDER BY "+key+" LIMIT 20",(first if prev is None else prev,last))
        rows=[tuple(r[a] for a in aliases) for r in result["results"]]
        assert rows and rows==expected[len(got):len(got)+len(rows)],"Exact row mismatch in part "+str(p["part"])
        got.extend(rows);prev=rows[-1][0];read+=result["meta"]["rows_read"]
    assert got==expected and got[-1][0]==last
    return read

def check_counts(sums):
    for t,n in sums.items():
        assert b.query("SELECT COUNT(*) AS n FROM "+b.plan.q(t))["results"]==[{"n":n}], "Unexpected candidate count: "+t

def report(data):
    print("NEXT_REPORT",json.dumps(data),flush=True)
    Path("compact-next-report.json").write_text(json.dumps(data,indent=2))

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    raw=Path("backup/bir-backup.enc").read_bytes()
    manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    target=b.api();assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME
    assert target["file_size"]<450_000_000
    if not b.quota():
        report({"status":"quota_stop","production_writes":0});return
    parts=[p for p in manifest["parts"] if p["stage"]=="data"]
    tables=[t["table"] for t in manifest["tables"]]
    ledger=read_ledger()
    sums=validate_ledger(ledger,parts,tables)
    pending=[r for r in ledger if r[3].startswith(PENDING)]
    assert all(r[1]==TABLE for r in pending)
    assert sum(sums.values())<=25000, "Current verification budget requires a smaller count strategy beyond 25k copied rows"
    done={r[0] for r in ledger}
    selection=[p for p in parts if p["table"]==TABLE and p["part"] not in done][:MAX_PARTS] if not pending else [p for p in parts if p["part"] in {r[0] for r in pending}]
    if not selection:
        report({"status":"table_complete","counts":sums,"production_writes":0});return
    ids={p["part"] for p in selection}
    # Recheck the most recent completed part in this table, in addition to full-table counts.
    prior=[r[0] for r in ledger if r[1]==TABLE and not r[3].startswith(PENDING)]
    check_id=max(prior) if prior else None
    requested=ids | ({check_id} if check_id is not None else set())
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        source=b.plan.sqlite.connect(str(Path(tmp)/"source.sqlite"));source.executescript(dump.decode());del dump
        assert source.execute("PRAGMA integrity_check").fetchone()==("ok",)
        _,_,_,objects,_=b.prepare(source,manifest)
        prepared=prepare_parts(source,parts,requested,TABLE)
        source.close()
    actual={(r["type"],r["name"],r["tbl_name"]) for r in b.query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]}
    assert actual in (objects,objects|ARCHIVE_OBJECTS,objects|ARCHIVE_OBJECTS|BUCKET_OBJECTS)
    if actual!=objects:verify_archive_inventory()
    if BUCKET_OBJECTS<=actual:verify_bucket_inventory()
    check_counts(sums)
    verified_reads=verify_part(prepared[check_id]) if check_id is not None else 0
    model=sum(p["estimated_row_and_index_writes"]+2 for p in selection)
    assert model<=b.WRITE_BUDGET
    if not b.quota():
        report({"status":"quota_stop","counts":sums,"production_writes":0});return
    if not pending:
        statements=[]
        for p in selection:
            statements.extend(prepared[p["part"]][4])
            statements.append("INSERT INTO bir_compact_copy_progress VALUES("+",".join(map(b.plan.literal,descriptor(p,True)))+")")
        print("NEXT_IMPORT_START",json.dumps({"parts":sorted(ids),"rows":sum(p["rows"] for p in selection),"modeled_writes":model}),flush=True)
        meta=b.import_native(b.sql_bytes(statements))
        print("NEXT_IMPORT_META",json.dumps({k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")}),flush=True)
        assert meta["rows_written"]+len(ids)<=b.WRITE_BUDGET and meta["rows_read"]<=b.READ_BUDGET
    else:
        meta=None
    current=read_ledger()
    expected_ledger=sorted(ledger+([descriptor(p,True) for p in selection] if not pending else []))
    assert current==expected_ledger
    totals=validate_ledger(current,parts,tables)
    check_counts(totals)
    for p in selection:
        verified_reads+=verify_part(prepared[p["part"]])
    # Only after exact readback; individual confirmations are safe to resume.
    confirmations=0
    for p in selection:
        response=b.query("UPDATE bir_compact_copy_progress SET prefix_sha256=part_sha256 WHERE part_id=? AND prefix_sha256=?",(p["part"],PENDING+p["sha256"]))
        assert response["meta"]["changes"]==1
        confirmations+=response["meta"]["rows_written"]
    final=read_ledger()
    assert final==sorted([descriptor(next(p for p in parts if p["part"]==r[0])) if r[0] in ids else r for r in current])
    report({"status":"verified_parts","parts":sorted(ids),"counts":totals,"new_rows":sum(p["rows"] for p in selection) if not pending else 0,"native_import_meta":meta,"confirmation_writes":confirmations,"exact_verification_reads":verified_reads,"candidate_size":b.api()["file_size"],"production_writes":0})

if __name__=="__main__":main()
