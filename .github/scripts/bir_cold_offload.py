"""Lossless cold payload offload. Preserve rows, prices, identities and all events."""
import os,json,hashlib,gzip,base64,subprocess,tempfile,urllib.request,urllib.error
from datetime import datetime,timezone
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from radar.archive_shards import provision
from radar.raw_payload import store_packed_records
from radar.archive_native_candidate import native_entry, open_packet, recover_entry
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

COMPACT=os.environ.get("BIR_COMPACT_OFFLOAD")=="1"
NATIVE=os.environ.get("BIR_NATIVE_OFFLOAD")=="1"
MAIN="7a01f5dc-f5f3-4ce7-a341-86f2381f702a" if COMPACT else "d8dd0219-8070-4f48-980d-312eba26209e"
TOKEN=os.environ["CF_D1_API_TOKEN"]
ROOT="https://api.cloudflare.com/client/v4/accounts/"+os.environ["CF_ACCOUNT_ID"]+"/d1/database"
REPO=os.environ["GITHUB_REPOSITORY"]
USAGE={}
def meter(db,result):
    m=result["meta"]; u=USAGE.setdefault(db,{"reads":0,"writes":0})
    u["reads"]+=int(m["rows_read"]);u["writes"]+=int(m["rows_written"])
    print(json.dumps({"offload_usage":USAGE}),flush=True)
def sha(value):return hashlib.sha256(value).hexdigest()
def api(path,body=None,full=False):
    req=urllib.request.Request(ROOT+path,data=None if body is None else json.dumps(body,ensure_ascii=False).encode(),headers={"Content-Type":"application/json","Authorization":"Bearer "+TOKEN})
    try:
        with urllib.request.urlopen(req,timeout=90) as r:d=json.load(r)
    except urllib.error.HTTPError as e:raise RuntimeError("D1 HTTP "+str(e.code)) from None
    if not d.get("success"):raise RuntimeError("D1 rejected operation")
    return d if full else d["result"]
def query(db,sql,params=()):
    r=api("/"+db+"/query",{"sql":sql,"params":list(params)})
    assert len(r)==1 and r[0]["success"]
    meter(db,r[0])
    return r[0]
def rows(db,sql,params=()):return query(db,sql,params)["results"]
def batches(db,statements):
    for i in range(0,len(statements),10):
        group=statements[i:i+10]
        result=api("/"+db+"/query",{"batch":group})
        assert len(result)==len(group) and all(x["success"] for x in result)
        for item in result:meter(db,item)
        yield from result
def gh(*args):return subprocess.check_output(["gh",*args],text=True).strip()


def projection(value):
    obj=json.loads(value)
    assert isinstance(obj,dict) and "_radar_raw_ref" not in obj
    if obj.get("_radar_raw_v")==1:
        original=gzip.decompress(base64.b64decode(obj["_radar_raw_gzip"],validate=True))
        assert sha(original)==obj["_radar_raw_sha256"]
        full=json.loads(original)
        assert full.get("category")==obj.get("category")
        assert [x for x in (full.get("ad_parameters") or []) if isinstance(x,dict) and x.get("p") in ("category","year_built")]==(obj.get("ad_parameters") or [])
    if COMPACT:
        assert obj.get("_radar_raw_v")==1, "Compact offload requires verified gzip"
        for k in ("account_id","account_parameters"):
            if k in obj:assert obj[k]==full.get(k)
        return {k:v for k,v in obj.items() if k not in ("_radar_raw_v","_radar_raw_gzip","_radar_raw_sha256")}
    result={}
    if "category" in obj:result["category"]=obj["category"]
    if "ad_parameters" in obj:
        result["ad_parameters"]=[x for x in (obj["ad_parameters"] or []) if isinstance(x,dict) and x.get("p") in ("category","year_built")]
    return result
def derive(salt):return hashlib.scrypt(TOKEN.encode(),salt=salt,n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
def unpack(blob):
    assert blob[:4]==b"BIP1"
    return json.loads(gzip.decompress(AESGCM(derive(blob[4:20])).decrypt(blob[20:32],blob[32:],b"bir-payload-packet-v1")))
def prepare_entries(selected,native=False):
    """Keep exact source envelope for CAS and the independently recoverable packet."""
    entries=[];by_hash={}
    for row in selected:
        v=row["raw_json"]
        if native:
            e,archived=native_entry(row["ad_id"],row["observed_at"],v)
        else:
            e={"ad_id":row["ad_id"],"observed_at":row["observed_at"],"sha256":sha(v.encode("utf-8")),"payload":v,"projection":projection(v)}
            archived=v
        h=e["sha256"]
        if h in by_hash and by_hash[h]!=archived:
            raise ValueError("Archive digest collision")
        by_hash[h]=archived
        entries.append(e)
    if len({e["ad_id"] for e in entries})!=len(entries):
        raise ValueError("Duplicate source identity")
    return entries,by_hash

def packet_bytes(package):
    salt,nonce=os.urandom(16),os.urandom(12)
    return b"BIP1"+salt+nonce+AESGCM(derive(salt)).encrypt(nonce,gzip.compress(json.dumps(package,ensure_ascii=False,separators=(",",":")).encode()),b"bir-payload-packet-v1")

def verify_packet_copy(copy,package,by_hash,digest):
    """Validate both the original archive bytes and the exact source envelope."""
    ref={"v":1,"archive":package["archive"],"packet_sha256":digest}
    opened=open_packet(copy,ref,derive)
    if opened!=package:
        raise ValueError("Independent packet differs")
    for entry in package["entries"]:
        payload,envelope=recover_entry(opened,dict(ref,sha256=entry["sha256"]),entry["ad_id"])
        if payload!=by_hash[entry["sha256"]] or envelope!=entry["payload"]:
            raise ValueError("Independent packet readback mismatch")

def upload_and_verify_packet(tag,name,encrypted,package,by_hash):
    """Read back through GitHub, not through the locally written file."""
    digest=sha(encrypted)
    with tempfile.TemporaryDirectory() as local,tempfile.TemporaryDirectory() as downloaded:
        p=Path(local,name);p.write_bytes(encrypted)
        gh("release","upload",tag,str(p),"-R",REPO)
        gh("release","download",tag,"-R",REPO,"-p",name,"-D",downloaded)
        copy=Path(downloaded,name).read_bytes()
        verify_packet_copy(copy,package,by_hash,digest)
    return digest

def pointer_for(entry,archive,tag,name,digest):
    ref={"v":1,"archive":archive,"sha256":entry["sha256"],"release":tag,"asset":name,"packet_sha256":digest}
    if "_radar_raw_ref" in entry["projection"]:
        raise ValueError("Invalid projection")
    pointer=json.dumps({"_radar_raw_ref":ref,**entry["projection"]},ensure_ascii=False,separators=(",",":"))
    if len(pointer.encode())>=len(entry["payload"].encode()):
        raise ValueError("Offload does not reduce source payload")
    return pointer

def main():
    assert REPO=="antonina-katlinskaya/kufar-radar" and len(TOKEN)>=24
    limit=int(os.environ.get("OFFLOAD_LIMIT","200"));assert 1<=limit<=2000
    # Native writes require explicit, compact-only, manually bounded opt-in.
    if NATIVE and (not COMPACT or limit>200 or os.environ.get("BIR_NATIVE_CONFIRM")!=f"pilot-{limit}"):
        raise RuntimeError("Native offload is limited to an explicitly confirmed compact pilot")
    # Bound selection and reserve quota proportionally to the requested batch.
    # No extra scheduled executions; stop on any failed readback or backup gate.
    import bir_compact_copy_bootstrap as budget_guard
    assert os.environ["CF_ACCOUNT_ID"]==budget_guard.ACCOUNT
    pages=max(10,(limit+99)//100*3)
    if COMPACT and limit<=200:
        pages=50  # bounded seek through sparse eligible records; <=5500 reads
    read_budget=max(30000,pages*110+limit*20+100)
    write_budget=max(3500,limit*6+100)
    if COMPACT and limit<=200:
        # Keep the pilot reservoir small; large legacy runs are unchanged.
        read_budget,write_budget=12000,1200
    def quota_ok(stage):
        spent_reads=sum(u["reads"] for u in USAGE.values())
        spent_writes=sum(u["writes"] for u in USAGE.values())
        assert spent_reads<=read_budget and spent_writes<=write_budget, "Offload usage exceeded budget"
        budget_guard.READ_BUDGET=read_budget
        budget_guard.WRITE_BUDGET=write_budget
        allowed=budget_guard.quota()
        if not allowed:
            print(json.dumps({"status":"skipped_quota","stage":stage,"verified":False,"offloaded":0,"deleted_rows":0}))
        return allowed
    if not quota_ok("start"):return
    main_info=api("/"+MAIN)
    if COMPACT:assert main_info["uuid"]==MAIN and main_info["name"]=="bir-compact-copy-20261218"
    main_bytes=int(main_info["file_size"])
    print(json.dumps({"main_bytes_before":main_bytes,"effective_offload_limit":limit}))
    # Bound physical reads using the existing inactive/observed index, even when no candidates remain.
    # Advance only after successful verification; wrap on the next run at end of table.
    key="bir_compact_cold_offload_cursor_v1" if COMPACT else "bir_cold_offload_cursor_v2"
    state=rows(MAIN,"SELECT value FROM service_state WHERE key=?",[key])
    cursor=json.loads(state[0]["value"]) if state else ["",0]
    if COMPACT and not state and pages<=10:
        first=rows(MAIN,"SELECT observed_at,rowid FROM (SELECT observed_at,rowid,raw_json FROM kufar_ads_live INDEXED BY kufar_live_present_observed WHERE present=0 ORDER BY observed_at,rowid LIMIT 6000) WHERE length(raw_json)>1024 AND json_extract(raw_json,'$._radar_raw_v')=1 ORDER BY observed_at,rowid LIMIT 1")
        if first:cursor=[first[0]["observed_at"],first[0]["rowid"]-1]
        # If the bounded seek found nothing, advance via the ordinary cursor pages.
        if not quota_ok("initial_seek"):return
    selected=[]; scanned=0; next_cursor=cursor
    for _ in range(pages):
        # SQLite's tuple inequality rescans equal timestamps. Seek each range separately.
        prefix="SELECT rowid AS cursor_rowid,ad_id,raw_json,observed_at,present FROM kufar_ads_live INDEXED BY kufar_live_present_observed WHERE present=0 AND "
        page=query(MAIN,prefix+"observed_at=? AND rowid>? ORDER BY rowid LIMIT ?",[*next_cursor,100])
        remaining=100-len(page["results"])
        if remaining:
            tail=query(MAIN,prefix+"observed_at>? ORDER BY observed_at,rowid LIMIT ?",[next_cursor[0],remaining])
            page["results"].extend(tail["results"])
            page["meta"]["rows_read"]+=tail["meta"]["rows_read"]
        assert page["meta"]["rows_read"]<=110, "Unexpected selection read amplification"
        scanned+=page["meta"]["rows_read"]
        if not page["results"]:
            next_cursor=["",0]
            break
        for row in page["results"]:
            next_cursor=[row["observed_at"],row["cursor_rowid"]]
            if row["present"]==0 and len(row["raw_json"])>1024 and '"_radar_raw_ref"' not in row["raw_json"] and (not COMPACT or json.loads(row["raw_json"]).get("_radar_raw_v")==1):
                selected.append(row)
                if len(selected)==limit:break
        if len(selected)==limit:break
        if len(page["results"])<100:
            next_cursor=["",0]
            break
    def save_cursor():
        query(MAIN,"INSERT INTO service_state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",[key,json.dumps(next_cursor),datetime.now(timezone.utc).isoformat()])
    print(json.dumps({"selection_rows_read":scanned,"selected":len(selected),"selection_read_cap":pages*110}))
    if not selected:
        if not quota_ok("before_cursor"):return
        save_cursor()
        print(json.dumps({"verified":True,"offloaded":0,"deleted_rows":0,"reason":"no eligible inactive payloads"}));return
    now=datetime.now(timezone.utc);stamp=now.isoformat()
    entries,by_hash=prepare_entries(selected,NATIVE)
    if COMPACT and limit<=200 and (sum(u["reads"] for u in USAGE.values())+4000>read_budget or sum(u["writes"] for u in USAGE.values())+900>write_budget):
        print(json.dumps({"status":"skipped_local_budget","stage":"before_archive","offloaded":0}));return
    if not quota_ok("before_archive"):return
    ARCHIVE_NAME,ARCHIVE,created=provision(
        lambda page:api("?per_page=100&page="+str(page),full=True),
        lambda name:api("",{"name":name},full=True),
        lambda dbid:api("/"+dbid),
        lambda dbid,schema:query(dbid,schema),
        sum(len(v.encode("utf-8")) for v in by_hash.values()))
    archive_before=int(api("/"+ARCHIVE)["file_size"])
    archive_records=[{"sha256":h,"payload":v,"payload_bytes":len(v.encode()),"created_at":stamp} for h,v in by_hash.items()]
    archive_write=store_packed_records(lambda sql,params:rows(ARCHIVE,sql,params),lambda statements:batches(ARCHIVE,statements),archive_records)
    # Independent permanent encrypted packet MUST be downloaded and verified
    # before any source reference is changed.
    package={"v":2 if NATIVE else 1,"archive":ARCHIVE_NAME,"created":stamp,"entries":entries}
    encrypted=packet_bytes(package)
    verify_packet_copy(encrypted,package,by_hash,sha(encrypted))
    digest=sha(encrypted);tag="bir-payload-"+now.strftime("%Y-%m")
    name="payload-"+now.strftime("%Y%m%dT%H%M%SZ")+"-"+digest[:16]+".enc"
    if subprocess.run(["gh","release","view",tag,"-R",REPO],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode!=0:
        gh("release","create",tag,"-R",REPO,"--target",os.environ["GITHUB_SHA"],"--title","Encrypted Bir payload archive "+now.strftime("%Y-%m"),"--notes","Verified encrypted original payloads. No automatic expiration. No plaintext.","--latest=false")
    if upload_and_verify_packet(tag,name,encrypted,package,by_hash)!=digest:
        raise RuntimeError("Uploaded packet digest mismatch")
    if COMPACT and limit<=200 and (sum(u["reads"] for u in USAGE.values())+1000>read_budget or sum(u["writes"] for u in USAGE.values())+400>write_budget):
        print(json.dumps({"status":"skipped_local_budget","stage":"before_source","offloaded":0}));return
    if not quota_ok("before_source"):return
    pointers={};statements=[]
    for e in entries:
        pointer=pointer_for(e,ARCHIVE_NAME,tag,name,digest)
        pointers[e["ad_id"]]=(pointer,e)
        statements.append({"sql":"UPDATE kufar_ads_live SET raw_json=? WHERE ad_id=? AND present=0 AND raw_json=?","params":[pointer,e["ad_id"],e["payload"]]})
    # Full-table COUNT scans consume the shared free D1 read quota.
    # Every affected identity is verified below; statements are UPDATE-only.
    # Global row counts remain part of the independent full backup audit.
    changed=[];saved=0;size_after=None
    for e,res in zip(entries,batches(MAIN,statements)):
        m=res["meta"];assert m["changes"] in (0,1)
        if m["changes"]:
            changed.append(e["ad_id"]);saved+=len(e["payload"].encode())-len(pointers[e["ad_id"]][0].encode());size_after=m.get("size_after")
    for i in range(0,len(changed),40):
        ids=changed[i:i+40]
        current=rows(MAIN,"SELECT ad_id,raw_json,observed_at,present FROM kufar_ads_live WHERE ad_id IN ("+",".join("?" for _ in ids)+")",ids)
        assert len(current)==len(ids)
        for row in current:
            pointer,e=pointers[row["ad_id"]]
            if row["raw_json"]==pointer:
                assert sha(by_hash[e["sha256"]].encode())==e["sha256"]
            else:
                assert row["observed_at"]!=e["observed_at"] or row["present"]==1,"Unexpected concurrent change"
    assert len(changed)<=len(entries)
    assert len(set(changed))==len(changed)
    assert sum(u["reads"] for u in USAGE.values())<=read_budget and sum(u["writes"] for u in USAGE.values())<=write_budget
    save_cursor()
    print(json.dumps({"main_before":main_bytes,"main_after":int(api("/"+MAIN)["file_size"]),"archive_before":archive_before,"archive_after":int(api("/"+ARCHIVE)["file_size"]),"actual_usage":USAGE}))
    print(json.dumps({"verified":True,"packet_version":package["v"],"selected":len(entries),"offloaded":len(changed),"source_bytes_saved":saved,"reported_main_bytes":size_after,"changed_identities_verified":len(changed),"global_count_check":"independent_backup_audit","archive_db":ARCHIVE_NAME,"archive_created":created,"archive_write":archive_write,"release":tag,"asset":name,"packet_sha256":digest,"deleted_rows":0}))
def repack():
    # Manual pilot only. All mutations in one D1 transaction per batch.
    assert REPO=="antonina-katlinskaya/kufar-radar"
    assert not COMPACT, "Legacy repack is disabled for compact D1"
    assert os.environ.get("REPACK_CONFIRM") in ("pilot-100","pilot-500","pilot-1000")
    limit=int(os.environ["REPACK_CONFIRM"].split("-")[1])
    read_budget={100:5000,500:25000,1000:50000}[limit]
    write_budget={100:2000,500:4000,1000:8000}[limit]
    from notifications.storage_maintenance import request, iso
    now=datetime.now(timezone.utc)
    start=now.replace(hour=0,minute=0,second=0,microsecond=0)
    q="""query($accountTag: string!, $start: Time!, $end: Time!) { viewer { accounts(filter:{accountTag:$accountTag}) { d1AnalyticsAdaptiveGroups(limit:1000,filter:{datetime_geq:$start,datetime_lt:$end}) { dimensions { datetimeHour } sum { rowsRead rowsWritten } } } } }"""
    d=request("https://api.cloudflare.com/client/v4/graphql",os.environ["CF_D1_ANALYTICS_TOKEN"],{"query":q,"variables":{"accountTag":os.environ["CF_ACCOUNT_ID"],"start":iso(start),"end":iso(now)}})
    assert not d.get("errors")
    groups=d["data"]["viewer"]["accounts"][0]["d1AnalyticsAdaptiveGroups"]
    assert 0<len(groups)<1000
    # Conservative pilot: reserve 1M reads and 30k writes for normal activity.
    assert sum(g["sum"]["rowsRead"] for g in groups)+1000000+read_budget<=5000000
    assert sum(g["sum"]["rowsWritten"] for g in groups)+30000+write_budget<=100000
    before=int(api("/"+MAIN)["file_size"])
    assert before<495000000
    schema=rows(MAIN,"SELECT type,name,sql FROM sqlite_schema WHERE tbl_name='kufar_ads_live' OR (type='table' AND upper(sql) LIKE '%REFERENCES%') OR name LIKE 'bir_repack_%'")
    assert not any(x["name"].startswith("bir_repack_") or (x["type"]=="table" and "REFERENCES" in (x["sql"] or "").upper()) for x in schema)
    assert [x["name"] for x in schema if x["type"]=="trigger"]==["opt_kufar_skip_fx_only_update"]
    cols="ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present"
    key="bir_repack_cursor_v1"
    state=rows(MAIN,"SELECT value FROM service_state WHERE key=?",[key])
    cursor=int(state[0]["value"]) if state else 0
    # Bounded rowid range, no full-table scan.
    selected=[]
    for _ in range({100:1,500:10,1000:20}[limit]):
        page=query(MAIN,"SELECT rowid AS rid,present,raw_json FROM kufar_ads_live WHERE rowid>? ORDER BY rowid LIMIT 500",[cursor])
        assert page["meta"]["rows_read"]<=510
        for row in page["results"]:
            cursor=row["rid"]
            if row["present"]==0 and json.loads(row["raw_json"]).get("_radar_raw_ref"):
                selected.append(row)
            if len(selected)==limit:break
        if len(selected)==limit or len(page["results"])<500:break
    for i in range(0,len(selected),20):
        group=selected[i:i+20]
        ids=",".join(str(int(x["rid"])) for x in group)
        probe=query(MAIN,"SELECT rowid FROM kufar_ads_live NOT INDEXED WHERE rowid IN ("+ids+") AND present=0 AND json_type(raw_json,\'$._radar_raw_ref\')=\'object\'")
        assert len(probe["results"])==len(group) and probe["meta"]["rows_read"]<=100
        assert USAGE[MAIN]["reads"]+1000<=read_budget and USAGE[MAIN]["writes"]+250<=write_budget
        # Recheck eligibility inside transaction; abort if any row changed status.
        sql=";".join([
            "CREATE TABLE bir_repack_buffer AS SELECT rowid AS original_rowid,* FROM kufar_ads_live NOT INDEXED WHERE rowid IN ("+ids+") AND present=0 AND json_type(raw_json,'$._radar_raw_ref')='object'",
            "CREATE TABLE bir_repack_guard(ok INTEGER NOT NULL CHECK(ok=1))",
            "INSERT INTO bir_repack_guard SELECT CASE WHEN COUNT(*)="+str(len(group))+" THEN 1 ELSE 0 END FROM bir_repack_buffer",
            "DELETE FROM kufar_ads_live WHERE rowid IN (SELECT original_rowid FROM bir_repack_buffer)",
            "INSERT INTO kufar_ads_live(rowid,"+cols+") SELECT original_rowid,"+cols+" FROM bir_repack_buffer",
            "INSERT INTO bir_repack_guard SELECT CASE WHEN NOT EXISTS(SELECT original_rowid,"+cols+" FROM bir_repack_buffer EXCEPT SELECT rowid,"+cols+" FROM kufar_ads_live WHERE rowid IN (SELECT original_rowid FROM bir_repack_buffer)) THEN 1 ELSE 0 END",
            "DROP TABLE bir_repack_buffer","DROP TABLE bir_repack_guard",
            "INSERT INTO service_state(key,value,updated_at) VALUES('"+key+"','"+str(group[-1]["rid"])+"',CURRENT_TIMESTAMP) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at"
        ])
        result=api("/"+MAIN+"/query",{"sql":sql,"params":[]})
        assert len(result)==9 and all(x["success"] for x in result)
        for x in result:meter(MAIN,x)
        assert USAGE[MAIN]["reads"]<=read_budget and USAGE[MAIN]["writes"]<=write_budget
    query(MAIN,"INSERT INTO service_state(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",[key,str(cursor)])
    print(json.dumps({"mode":"repack","verified":True,"processed":len(selected),"before":before,"after":int(api("/"+MAIN)["file_size"]),"usage":USAGE,"cursor":cursor}))

if __name__=="__main__":
    if os.environ.get("REPACK_CONFIRM"):repack()
    else:main()

