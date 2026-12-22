"""Lossless, quota-bounded cold advertisement copy into the isolated candidate.
Keep the existing verified 24k direct rows and every remaining active ad hot.
Only inactive suffix rows enter immutable packed blocks and cold profile indexes.
Never access or mutate production. Pending batches are read back before acknowledgement.
"""
import collections, gzip, hashlib, json, os
from pathlib import Path
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
from bir_ads_packed_model import load_snapshot, fingerprint, pack_block, MAX_ROWS, MAX_COMPRESSED_BYTES

PREFIX=24000
TABLE="kufar_ads_live"
BLOCK="kufar_ads_cold_blocks"
INDEX="kufar_ads_profile_index"
LEDGER="bir_compact_ads_progress"
BATCH=256
DDL={
 BLOCK:"CREATE TABLE kufar_ads_cold_blocks(bucket_id INTEGER NOT NULL,block_no INTEGER NOT NULL,membership BLOB NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_no)) WITHOUT ROWID",
 INDEX:"CREATE TABLE kufar_ads_profile_index(profile_id TEXT NOT NULL,block_no INTEGER NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,archived_count INTEGER NOT NULL,active_count INTEGER NOT NULL,inactive_count INTEGER NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(profile_id,block_no)) WITHOUT ROWID",
 LEDGER:"CREATE TABLE bir_compact_ads_progress(batch_id INTEGER PRIMARY KEY,source_sha256 TEXT NOT NULL,batch_sha256 TEXT NOT NULL,block_count INTEGER NOT NULL,index_count INTEGER NOT NULL,ad_count INTEGER NOT NULL,verified INTEGER NOT NULL CHECK(verified IN(0,1)))"
}
COLS={BLOCK:("bucket_id","block_no","membership","payload","sha256","row_count"),
      INDEX:("profile_id","block_no","payload","sha256","archived_count","active_count","inactive_count","updated_at")}
BYTES={BLOCK:{"membership","payload"},INDEX:{"payload"}}
METER={"reads":0,"writes":0}
def query(sql,params=()):
    r=b.query(sql,params);m=r["meta"]
    METER["reads"]+=int(m["rows_read"]);METER["writes"]+=int(m["rows_written"])
    return r["results"]
def native(lines):
    assert all(len((x+";").encode())<=p.MAX_SQL_BYTES for x in lines)
    m=b.import_native(b.sql_bytes(lines))
    METER["reads"]+=int(m["rows_read"]);METER["writes"]+=int(m["rows_written"])
    return m
def allowed(writes=0,reads=0):
    b.WRITE_BUDGET=METER["writes"]+writes+500
    b.READ_BUDGET=METER["reads"]+reads+2000
    return b.quota()
def sql_insert(table,row):
    return "INSERT INTO "+table+" VALUES("+",".join(map(p.literal,row))+")"
def split(rows,limit,packer,max_bytes):
    pos=0
    while pos<len(rows):
        end=min(pos+limit,len(rows))
        while True:
            chunk=rows[pos:end];payload,digest=packer(chunk)
            if len(payload)<=max_bytes:break
            if end-pos<=1:raise RuntimeError("Single archive entry exceeds safe payload size")
            end=pos+(end-pos)//2
        yield chunk,payload,digest
        pos=end
def pack_ids(ids):
    raw=json.dumps({"v":1,"active":[],"inactive":ids},ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()
    return gzip.compress(raw,compresslevel=9,mtime=0),hashlib.sha256(raw).hexdigest()
def make_plan(rows,fields):
    ad,profile,present=[fields.index(k) for k in ("ad_id","profile_id","present")]
    assert len(rows)>=PREFIX and all(r[present] in (0,1) for r in rows)
    cold=[r for r in rows[PREFIX:] if r[present]==0]
    hot=[r for r in rows[PREFIX:] if r[present]==1]
    assert len({str(r[ad]) for r in rows})==len(rows)
    assert all(r[profile] is not None for r in cold)
    assert len(cold)+len(hot)+PREFIX==len(rows)
    buckets=collections.defaultdict(list);profiles=collections.defaultdict(list)
    for row in cold:
        buckets[fingerprint(row[ad])[0]].append(row)
        profiles[str(row[profile])].append(str(row[ad]))
    records=[]
    for bucket,items in sorted(buckets.items()):
        for no,(chunk,payload,digest) in enumerate(split(items,MAX_ROWS,pack_block,MAX_COMPRESSED_BYTES)):
            tags=b"".join(sorted(fingerprint(r[ad])[1] for r in chunk))
            assert [tuple(x) for x in json.loads(gzip.decompress(payload))]==[tuple(x) for x in chunk]
            records.append((BLOCK,(bucket,no,tags,payload,digest,len(chunk))))
    for profile_id,ids in sorted(profiles.items()):
        for no,(chunk,payload,digest) in enumerate(split(sorted(ids),3000,pack_ids,30000)):
            assert json.loads(gzip.decompress(payload))=={"v":1,"active":[],"inactive":chunk}
            records.append((INDEX,(profile_id,no,payload,digest,len(chunk),0,len(chunk),"2026-12-18T00:00:00Z")))
    assert sum(r[-1] for t,r in records if t==BLOCK)==sum(r[4] for t,r in records if t==INDEX)==len(cold)
    return records,len(cold),len(hot)
def descriptor(i,batch,verified):
    digest=b.sha(b.sql_bytes([sql_insert(t,r) for t,r in batch]))
    return (i,b.SOURCE_HASH,digest,sum(t==BLOCK for t,r in batch),
            sum(t==INDEX for t,r in batch),sum(r[-1] for t,r in batch if t==BLOCK),verified)
def verify(batch):
    for table in (BLOCK,INDEX):
        rows=[r for t,r in batch if t==table]
        cols=COLS[table]
        select=",".join("hex("+c+") AS "+c if c in BYTES[table] else c for c in cols)
        for start in range(0,len(rows),6):
            part=rows[start:start+6]
            clauses=" OR ".join("("+cols[0]+"=? AND "+cols[1]+"=?)" for _ in part)
            args=tuple(v for r in part for v in r[:2])
            actual=query("SELECT "+select+" FROM "+table+" WHERE "+clauses,args)
            actual=[tuple(bytes.fromhex(r[c]) if c in BYTES[table] else r[c] for c in cols) for r in actual]
            assert sorted(actual)==sorted(part),"Candidate archive readback differs"
def report(status,**kwargs):
    out=dict(status=status,production_writes=0,production_reads=0,candidate_usage=METER.copy(),**kwargs)
    print("PACKED_ADS_COPY",json.dumps(out),flush=True)
    Path("packed-ads-copy-report.json").write_text(json.dumps(out,indent=2))
def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT
    assert os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    target=b.api();assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME and target["file_size"]<450_000_000
    if not allowed(0,60000):return report("quota_stop_before_read")
    # Require the independently verified archive, exact direct prefix and frozen snapshot.
    g=query("SELECT COUNT(*) AS n, SUM(row_count) AS rows, SUM(verified) AS verified FROM bir_compact_bucket_progress")
    assert g==[{"n":4096,"rows":236398,"verified":4096}]
    source,manifest,_=load_snapshot()
    fields,keys,fp,nidx=p.shape(source,TABLE)
    assert fields==["rowid","ad_id","profile_id","observed_at","list_time","price_eur","price_byn","area","rooms","floor","address","title","url","raw_json","first_seen","last_seen","present"]
    rows=list(p.ordered(source,TABLE,fields,keys))
    assert len(rows)==next(x["rows"] for x in manifest["tables"] if x["table"]==TABLE)==50497
    source.close()
    direct=query("SELECT part_id,part_sha256,prefix_sha256,loaded_rows,total_rows,source_sha256 FROM bir_compact_copy_progress WHERE table_name=? ORDER BY part_id",(TABLE,))
    parts=[x for x in manifest["parts"] if x["stage"]=="data" and x["table"]==TABLE]
    assert direct==[dict(part_id=x["part"],part_sha256=x["sha256"],prefix_sha256=x["sha256"],loaded_rows=x["rows"],total_rows=x["rows"],source_sha256=b.SOURCE_HASH) for x in parts[:len(direct)]]
    assert sum(x["loaded_rows"] for x in direct)==PREFIX
    assert query("SELECT COUNT(*) AS n FROM kufar_ads_live")==[{"n":PREFIX}]
    records,cold,hot=make_plan(rows,fields)
    batches=[records[i:i+BATCH] for i in range(0,len(records),BATCH)]
    expected=[descriptor(i,batch,1) for i,batch in enumerate(batches)]
    cols=("batch_id","source_sha256","batch_sha256","block_count","index_count","ad_count","verified")
    def ledger():
        return [tuple(r[c] for c in cols) for r in query("SELECT "+",".join(cols)+" FROM "+LEDGER+" ORDER BY batch_id")]
    schema={r["name"] for r in query("SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")}
    present=set(DDL)&schema
    if not present:
        if not allowed(30,2000):return report("quota_stop_before_schema",cold_ads=cold,hot_ads_remaining=hot)
        native(list(DDL.values()))
    else:assert present==set(DDL),"Partial candidate archive schema"
    marks=ledger()
    assert len(marks)<=len(expected) and all(row in (expected[i],(*expected[i][:-1],0)) for i,row in enumerate(marks))
    assert all(r[-1]==1 for r in marks[:-1])
    def inventory(marks):
        assert query("SELECT COUNT(*) AS n,COALESCE(SUM(row_count),0) AS ads FROM "+BLOCK)==[{"n":sum(r[3] for r in marks),"ads":sum(r[5] for r in marks)}]
        assert query("SELECT COUNT(*) AS n FROM "+INDEX)==[{"n":sum(r[4] for r in marks)}]
    inventory(marks)
    status="batch_limit";new=0
    for _ in range(12):
        pending=bool(marks and marks[-1][-1]==0)
        i=len(marks)-int(pending)
        if i==len(batches):status="packed_ads_snapshot_verified";break
        batch=batches[i]
        if not allowed(2 if pending else 2*len(batch)+4,40000):
            status="quota_stop";break
        if not pending:
            meta=native([sql_insert(t,r) for t,r in batch]+[sql_insert(LEDGER,descriptor(i,batch,0))])
            assert meta["rows_written"]<=2*len(batch)+2,"Native write model exceeded; resume verification only"
            marks.append(descriptor(i,batch,0));assert ledger()==marks
        verify(batch)
        query("UPDATE "+LEDGER+" SET verified=1 WHERE batch_id=? AND verified=0",(i,))
        marks[i]=expected[i];assert ledger()==marks
        new+=1
        assert b.api()["file_size"]<450_000_000
    inventory(marks)
    if marks==expected:status="packed_ads_snapshot_verified"
    report(status,source_ads=len(rows),direct_ads=PREFIX,cold_ads=cold,hot_ads_remaining=hot,
           verified_cold_ads=sum(r[5] for r in marks if r[-1]==1),
           verified_blocks=sum(r[3] for r in marks if r[-1]==1),
           verified_indexes=sum(r[4] for r in marks if r[-1]==1),
           total_blocks=sum(r[3] for r in expected),total_indexes=sum(r[4] for r in expected),
           new_verified_batches=new,candidate_size=b.api()["file_size"],
           remaining_archive_records=sum(r[3]+r[4] for r in expected if r[0]>=len(marks)),
           live_switch="not_started")
if __name__=="__main__":main()
