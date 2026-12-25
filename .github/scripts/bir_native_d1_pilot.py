"""Explicit isolated native offload release + D1 roundtrip; never calls offload.main."""
import os,sys,json,gzip,hashlib,sqlite3,re,tempfile,subprocess
from pathlib import Path
from datetime import datetime,timezone
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pysqlite3 as sqlite
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
import bir_cold_offload as offload
import bir_compact_copy_bootstrap as budget
from radar.raw_payload import store_packed_records,read_archive_records,decode_raw
from radar.archive_native_candidate import open_packet,recover_entry

TEST="78808ef4-bf16-463a-8375-bd89a27ade4d"
TEST_NAME="bir-compaction-rehearsal-20261217"
P="bir_native_v5_pilot_"
SOURCE=P+"source"
TABLES={x:P+x for x in ("raw_payloads","raw_payload_blocks","raw_payload_lookup")}
ARCHIVE_NAME="bir-raw-history-01" # simulated pointer identity, never queried by this test
LIMIT=24
MAX_READS,MAX_WRITES=3000,500
COLS="ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present".split(",")
def check(c,m):
    if not c:raise RuntimeError(m)
def usage():
    u=offload.USAGE.get(TEST,{"reads":0,"writes":0})
    check(set(offload.USAGE)<= {TEST},"unexpected D1 target")
    check(u["reads"]<=MAX_READS and u["writes"]<=MAX_WRITES,"pilot budget exceeded")
    return dict(u)
def query(sql,params=()):
    r=offload.query(TEST,sql,params);usage();return r
def rows(sql,params=()):return query(sql,params)["results"]
def batch(items):
    check(len(items)<=10,"batch size")
    r=list(offload.batches(TEST,items));usage();return r
def mapped(sql):
    for old,new in TABLES.items():
        sql=re.sub(r"\b"+old+r"\b",new,sql)
    return sql
def archive_query(sql,p):
    result=rows(mapped(sql),p)
    if "sqlite_schema" in sql:
        reverse={v:k for k,v in TABLES.items()}
        for row in result:row["name"]=reverse.get(row["name"],row["name"])
    return result
def archive_batch(items):
    return batch([dict(x,sql=mapped(x["sql"])) for x in items])
def infosize():
    info=offload.api("/"+TEST)
    check(info["uuid"]==TEST and info["name"]==TEST_NAME,"isolated DB identity")
    return int(info["file_size"])
def all_source():
    return {r["ad_id"]:r for r in rows("SELECT "+",".join(COLS)+" FROM "+SOURCE+" ORDER BY ad_id")}
def check_quota():
    check(os.environ.get("CF_ACCOUNT_ID")==budget.ACCOUNT,"account")
    budget.READ_BUDGET=MAX_READS;budget.WRITE_BUDGET=MAX_WRITES
    check(budget.quota(),"quota gate refused isolated pilot")
def restore_snapshot():
    raw=Path("backup/bir-backup.enc").read_bytes()
    check(raw[:4]==b"BIR1","backup format")
    key=hashlib.scrypt(offload.TOKEN.encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as d:
        db=sqlite.connect(str(Path(d)/"snapshot.sqlite"))
        db.row_factory=sqlite.Row
        db.executescript(dump.decode("utf-8"))
        check(db.execute("PRAGMA integrity_check").fetchone()[0]=="ok","backup integrity")
        fields=",".join(COLS)
        chosen=[dict(r) for r in db.execute(f"SELECT {fields} FROM kufar_ads_live WHERE present=0 AND length(raw_json)>1024 AND json_extract(raw_json,'$._radar_raw_v')=1 ORDER BY observed_at,rowid LIMIT ?",(LIMIT,))]
        controls=[dict(db.execute(f"SELECT {fields} FROM kufar_ads_live WHERE present=1 LIMIT 1").fetchone()),dict(db.execute(f"SELECT {fields} FROM kufar_ads_live WHERE json_type(raw_json,'$._radar_raw_ref')='object' LIMIT 1").fetchone())]
        ddl=db.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='kufar_ads_live'").fetchone()[0]
        db.close()
    check(len(chosen)==LIMIT,"insufficient cold entries")
    new,count=re.subn(r'(?i)^CREATE\s+TABLE\s+(?:"kufar_ads_live"|kufar_ads_live)(?=\s*\()', "CREATE TABLE "+SOURCE,ddl,count=1)
    check(count==1,"source DDL")
    return chosen,controls,new,offload.sha(raw)
def main():
    check(offload.REPO=="antonina-katlinskaya/kufar-radar","repository")
    check(os.environ.get("GITHUB_REF")=="refs/heads/bir-compaction-rehearsal-v2","isolated branch only")
    check(os.environ.get("BIR_NATIVE_PILOT_CONFIRM")=="isolated-24","pilot opt-in")
    check_quota()
    chosen,controls,ddl,backup_sha=restore_snapshot()
    baseline_size=infosize()
    check(not rows("SELECT name FROM sqlite_schema WHERE name LIKE ?",[P+"%"]),"pre-existing pilot state; inspect, do not overwrite")
    tag="bir-native-rehearsal-"+os.environ["GITHUB_RUN_ID"]+"-"+os.environ["GITHUB_RUN_ATTEMPT"]
    check(subprocess.run(["gh","release","view",tag,"-R",offload.REPO],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode!=0,"release already exists")
    report={"backup_sha256":backup_sha,"isolated_db":TEST_NAME,"production_writes":0,"active_and_existing_ref_controls":len(controls),"source_rows":len(chosen),"baseline_db_bytes":baseline_size}
    owns_tables=False;owns_release=False
    try:
        owns_tables=True
        query(ddl)
        query("CREATE TABLE "+TABLES["raw_payloads"]+"(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL) WITHOUT ROWID")
        fields=",".join(COLS);marks=",".join("?" for _ in COLS)
        all_rows=chosen+controls
        for i in range(0,len(all_rows),10):
            batch([{"sql":"INSERT INTO "+SOURCE+"("+fields+") VALUES("+marks+")","params":[r[c] for c in COLS]} for r in all_rows[i:i+10]])
        baseline=all_source()
        check(set(baseline)=={r["ad_id"] for r in all_rows},"source seed identities")
        for r in all_rows:
            check(baseline[r["ad_id"]]==r,"source seed parity")
        report["size_after_source_seed"]=infosize()
        selected=[baseline[r["ad_id"]] for r in chosen]
        entries,by_hash=offload.prepare_entries(selected,native=True)
        stamp=datetime.now(timezone.utc).isoformat()
        records=[{"sha256":h,"payload":v,"payload_bytes":len(v.encode()),"created_at":stamp} for h,v in by_hash.items()]
        check_quota()
        report["archive_write"]=store_packed_records(archive_query,archive_batch,records)
        check(report["archive_write"]["verified"]==len(records),"archive write verification")
        before_replay=usage()
        report["archive_replay"]=store_packed_records(archive_query,archive_batch,records)
        check(report["archive_replay"]["newly_packed"]==0,"replay not idempotent")
        report["replay_rows_written"]=usage()["writes"]-before_replay["writes"]
        report["size_after_archive"]=infosize()
        report["actual_packed_blob_bytes"]=rows("SELECT COALESCE(SUM(length(payload)),0) AS n FROM "+TABLES["raw_payload_blocks"])[0]["n"]
        package={"v":2,"archive":ARCHIVE_NAME,"created":stamp,"entries":entries}
        encrypted=offload.packet_bytes(package);digest=offload.sha(encrypted)
        name="payload-"+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+digest[:16]+".enc"
        # Draft release is isolated from existing monthly production releases.
        offload.gh("release","create",tag,"-R",offload.REPO,"--target",os.environ["GITHUB_SHA"],"--draft","--title","Temporary native archive roundtrip","--notes","Encrypted rehearsal only; removed after verification.")
        owns_release=True
        check(offload.upload_and_verify_packet(tag,name,encrypted,package,by_hash)==digest,"GitHub release readback")
        report["github_release_upload_download"]=True
        report["encrypted_packet_bytes"]=len(encrypted)
        # A row returned to active status between selection and CAS must be skipped.
        conflict=entries[0]["ad_id"]
        query("UPDATE "+SOURCE+" SET present=1,observed_at=? WHERE ad_id=?",["rehearsal-concurrent",conflict])
        expected=dict(baseline)
        expected[conflict]=dict(expected[conflict],present=1,observed_at="rehearsal-concurrent")
        pointers={e["ad_id"]:offload.pointer_for(e,ARCHIVE_NAME,tag,name,digest) for e in entries}
        changed=[];saved=0
        check_quota()
        for start in range(0,len(entries),10):
            group=entries[start:start+10]
            result=batch([{"sql":"UPDATE "+SOURCE+" SET raw_json=? WHERE ad_id=? AND present=0 AND raw_json=?","params":[pointers[e["ad_id"]],e["ad_id"],e["payload"]]} for e in group])
            for e,r in zip(group,result):
                n=r["meta"]["changes"]
                check(n==(0 if e["ad_id"]==conflict else 1),"CAS outcome")
                if n:
                    aid=e["ad_id"];changed.append(aid)
                    expected[aid]=dict(expected[aid],raw_json=pointers[aid])
                    saved+=len(e["payload"].encode())-len(pointers[aid].encode())
        check(all_source()==expected,"source pointer / non-payload parity")
        restored={r["sha256"]:r["payload"] for r in read_archive_records(archive_query,list(by_hash))}
        for e in entries:
            if e["ad_id"] in changed:
                check(decode_raw(pointers[e["ad_id"]],lambda h:restored[h])==decode_raw(e["payload"]),"D1 archive recovery")
        report.update({"pointer_updates":len(changed),"concurrent_row_skipped":True,"logical_saved_bytes":saved,"size_after_pointer_updates":infosize()})
        # Download again, then restore from the encrypted packet alone, without reading the D1 archive.
        with tempfile.TemporaryDirectory() as d:
            offload.gh("release","download",tag,"-R",offload.REPO,"-p",name,"-D",d)
            opened=open_packet(Path(d,name).read_bytes(),{"archive":ARCHIVE_NAME,"packet_sha256":digest},offload.derive)
            for start in range(0,len(changed),10):
                group=changed[start:start+10]
                statements=[]
                for aid in group:
                    ref=json.loads(pointers[aid])["_radar_raw_ref"]
                    native,envelope=recover_entry(opened,ref,aid)
                    check(offload.sha(native.encode())==ref["sha256"],"native digest")
                    statements.append({"sql":"UPDATE "+SOURCE+" SET raw_json=? WHERE ad_id=? AND present=0 AND raw_json=?","params":[envelope,aid,pointers[aid]]})
                    expected[aid]=dict(expected[aid],raw_json=baseline[aid]["raw_json"])
                result=batch(statements)
                check(all(r["meta"]["changes"]==1 for r in result),"rollback CAS")
        check(all_source()==expected,"exact rollback parity")
        check(all(expected[aid]["raw_json"]==baseline[aid]["raw_json"] for aid in baseline),"exact source envelopes")
        report["packet_only_rollback_verified"]=len(changed)
        report["all_non_payload_data_and_controls_preserved"]=True
        report["total_source_rows_after"]=len(expected)
        report["verified"]=True
    finally:
        try:
            if owns_tables:
                for name in [SOURCE,*TABLES.values()]:
                    query("DROP TABLE IF EXISTS "+name)
                check(not rows("SELECT name FROM sqlite_schema WHERE name LIKE ?",[P+"%"]),"pilot cleanup incomplete")
                report["isolated_d1_cleanup"]=True
                report["size_after_cleanup"]=infosize()
        finally:
            if owns_release:
                offload.gh("release","delete",tag,"-R",offload.REPO,"--yes")
                result=subprocess.run(["gh","release","view",tag,"-R",offload.REPO],capture_output=True,text=True)
                check(result.returncode!=0 and "release not found" in result.stderr.lower(),"release cleanup not confirmed")
                ref_path="repos/"+offload.REPO+"/git/ref/tags/"+tag
                tag_result=subprocess.run(["gh","api",ref_path],capture_output=True,text=True)
                if tag_result.returncode==0:
                    offload.gh("api","--method","DELETE","repos/"+offload.REPO+"/git/refs/tags/"+tag)
                    tag_result=subprocess.run(["gh","api",ref_path],capture_output=True,text=True)
                check(tag_result.returncode!=0 and ("404" in tag_result.stderr or "not found" in tag_result.stderr.lower()),"temporary tag cleanup not confirmed")
                report["temporary_release_removed"]=True
    report["d1_usage"]=usage()
    print(json.dumps(report,sort_keys=True))
    with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f:f.write("## Isolated native D1 and GitHub release rehearsal\n\n```json\n"+json.dumps(report,indent=2)+"\n```\n")
if __name__=="__main__":main()
