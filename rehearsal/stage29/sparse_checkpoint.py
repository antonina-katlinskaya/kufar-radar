"""Independent baseline anchor + recurring sparse checkpoints.

Immutable history and archives are encrypted once; subsequent checkpoints
contain only the four changing role DBs. Their authenticated headers bind
them to the exact anchor manifest, cut and epoch. No Cloudflare credential
is accepted here. Capture must already be coordinated and verified.
"""
import contextlib,gzip,json,os,re,shutil,tempfile
from pathlib import Path
import pysqlite3 as sqlite
from rehearsal.stage27.envelope import seal,recover,sha,canonical
from rehearsal.stage27.verify import database_fingerprint,verify_packets,verify_payloads,projection,original_json
from rehearsal.stage29.runtime_entry import Runtime,ORIGINAL,validate_config
from rehearsal.stage28.overlay_runtime import LocalDB,ROLES
from rehearsal.stage29.baseline_freeze import verify as verify_seal
from rehearsal.stage29.runtime_entry import schema_metadata

def require(ok,msg):
    if not ok:raise ValueError(msg)
def open_db(path):
    return sqlite.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
def stable(path):
    path=Path(path)
    for suffix in ("-wal","-journal"):
        p=Path(str(path)+suffix)
        require(not p.exists() or not p.stat().st_size,"Uncheckpointed capture")
    raw=path.read_bytes()
    with contextlib.closing(open_db(path)) as db:fp=database_fingerprint(db)
    require(sha(raw)==sha(path.read_bytes()),"Capture changed during verification")
    return raw,fp
def archive_index(packets,archives):
    by_asset,by_hash,report=verify_packets(packets)
    seen=set()
    for role,path in archives.items():
        with contextlib.closing(open_db(path)) as db:
            require(set(database_fingerprint(db)["tables"])=={"raw_payloads"},"Unexpected archive schema")
            for h,p,n,t in db.execute("SELECT sha256,payload,payload_bytes,created_at FROM raw_payloads"):
                require(sha(p.encode())==h and len(p.encode())==n and isinstance(t,str) and t,"Archive payload invalid")
                original_json(p)
                require(by_hash.get((role,h))==p,"Archive packet missing or differs")
                seen.add((role,h))
    require(seen==set(by_hash),"Archive and packet inventory differ")
    index={}
    for (tag,asset,digest),(archive,records) in by_asset.items():
        for (ad,h),obj in records.items():
            index[sha(canonical([archive,tag,asset,digest,ad,h]))]=sha(canonical(projection(obj)))
    return index,report
def check_refs(db,index):
    count=0
    for ad,raw in db.execute("SELECT ad_id,raw_json FROM kufar_ads_live"):
        obj=json.loads(raw)
        if "_radar_raw_ref" not in obj:original_json(raw);continue
        ref=obj["_radar_raw_ref"]
        require(ref["v"]==1,"Unknown reference version")
        k=sha(canonical([ref["archive"],ref["release"],ref["asset"],ref["packet_sha256"],str(ad),ref["sha256"]]))
        require(index.get(k)==sha(canonical(projection(obj))),"Unresolved archive reference")
        count+=1
    return count
def write_asset(root,name,raw,meta,recipients):
    require(re.fullmatch(r"[a-z0-9-]+\.krb",name),"Invalid asset name")
    blob,header=seal(gzip.compress(raw,compresslevel=5),meta,recipients)
    (root/name).write_bytes(blob)
    return {"name":name,"sha256":sha(blob),"bytes":len(blob),"metadata":{k:v for k,v in header.items() if k!="recipients"}}
def write_db(root,role,path,meta,recipients):
    raw,fp=stable(path)
    return write_asset(root,role+".krb",raw,{**meta,"role":role,"kind":"sparse-sqlite","file_sha256":sha(raw),"fingerprint":sha(canonical(fp)),"rows":fp["rows"]},recipients)
def publish_atomic(dest,build):
    dest=Path(dest);require(not dest.exists(),"Refuse to replace an existing checkpoint")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sparse-checkpoint-",dir=dest.parent) as temp:
        out=Path(temp)/"verified";out.mkdir()
        report=build(out);(out/"manifest.json").write_bytes(canonical(report))
        out.rename(dest)
    return report
def write_anchor(base,archives,packets,cfg,recipients,destination):
    validate_config(cfg)
    require(all(re.fullmatch(r"bir-raw-history-(0[1-9]|10)",r) for r in archives),"Unexpected archive role")
    index,packet_report=archive_index(packets,archives)
    with contextlib.closing(open_db(base)) as db:
        b=LocalDB(db);seal_rows=verify_seal(b,ORIGINAL)
        require(len(seal_rows)==1 and seal_rows[0]["cut_id"]==cfg["cut_id"],"Baseline cut differs")
        require(schema_metadata(b)[1]==cfg["schema_digest"],"Baseline schema differs")
        refs=check_refs(db,index)
        initial_sequences=b.query("SELECT name,seq FROM sqlite_sequence ORDER BY name")
    meta={"cut_id":cfg["cut_id"],"epoch":cfg["epoch"],"schema_digest":cfg["schema_digest"]}
    def build(out):
        assets=[write_db(out,"baseline",base,meta,recipients)]
        for role,path in sorted(archives.items()):assets.append(write_db(out,role,path,meta,recipients))
        # Retain exact packet payload and original asset provenance, even for
        # records no longer referenced by the latest current-state database.
        pack=[{"metadata":m,"packet":json.loads(gzip.decompress(p))} for m,p in packets]
        assets.append(write_asset(out,"packets.krb",canonical(pack),{**meta,"kind":"sparse-archive-packets"},recipients))
        (out/"archive-index.json").write_bytes(canonical(index))
        return {"version":1,"type":"sparse-anchor",**meta,"config":cfg,"initial_sequences":initial_sequences,"archive_index_sha256":sha(canonical(index)),"archive_refs":refs,"packet_report":packet_report,"files":assets}
    return publish_atomic(destination,build)
def load_anchor_manifest(anchor,expected):
    a=Path(anchor);raw=(a/"manifest.json").read_bytes()
    require(sha(raw)==expected,"Anchor manifest digest differs")
    m=json.loads(raw);require(m["type"]=="sparse-anchor" and m["version"]==1,"Invalid anchor")
    index_raw=(a/"archive-index.json").read_bytes();require(sha(index_raw)==m["archive_index_sha256"],"Anchor reference index differs")
    for item in m["files"]:
        require(re.fullmatch(r"[a-z0-9-]+\.krb",item["name"]),"Invalid anchor asset name")
        p=a/item["name"];require(p.stat().st_size==item["bytes"] and sha(p.read_bytes())==item["sha256"],"Anchor asset damaged")
    return m,json.loads(index_raw)
def delta_report(paths,cfg,index):
    require(set(paths)==set(ROLES),"Incomplete delta set")
    reports={}
    for role,path in paths.items():
        _,fp=stable(path);reports[role]=fp
        with contextlib.closing(open_db(path)) as db:
            require(db.execute("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1").fetchall()==[(role,cfg["cut_id"],cfg["schema_digest"])],"Delta role identity differs")
            require(db.execute("SELECT COUNT(*) FROM overlay_revision WHERE id=1").fetchone()[0]==1,"Missing revision")
    with contextlib.closing(open_db(paths["shared"])) as db:
        require(db.execute("SELECT mode,epoch,closed FROM cutover_control WHERE id=1").fetchall()==[("overlay",cfg["epoch"],0)],"Not a confirmed open overlay checkpoint")
        require(db.execute("SELECT COUNT(*) FROM cutover_owners").fetchone()[0]==0,"Checkpoint contains active or uncertain owners")
        require(db.execute("SELECT COUNT(*) FROM stage29_tick_runs WHERE state='running'").fetchone()[0]==0,"Checkpoint contains unfinished relay slot")
        ticks=dict(db.execute("SELECT state,COUNT(*) FROM stage29_tick_runs GROUP BY state"))
    with contextlib.closing(open_db(paths["ads"])) as db:
        refs=check_refs(db,index);pending=db.execute("SELECT COUNT(*) FROM pending_proposals").fetchone()[0]
    with contextlib.closing(open_db(paths["bridge"])) as db:
        applied=db.execute("SELECT COUNT(*) FROM proposal_applied_versions").fetchone()[0]
    return reports,{"pending_proposals":pending,"applied_versions":applied,"ticks":ticks,"delta_archive_refs":refs}
def write_delta(paths,cfg,anchor,anchor_digest,recipients,destination,captured_at):
    validate_config(cfg);m,index=load_anchor_manifest(anchor,anchor_digest)
    require(m["config"]==cfg and captured_at,"Anchor/cut mismatch")
    reports,state=delta_report(paths,cfg,index)
    meta={"cut_id":cfg["cut_id"],"epoch":cfg["epoch"],"schema_digest":cfg["schema_digest"],"anchor_sha256":anchor_digest,"captured_at":captured_at}
    def build(out):
        assets=[write_db(out,role,path,meta,recipients) for role,path in sorted(paths.items())]
        # Bind the complete inventory and state in an authenticated layout.
        layout={"config":cfg,"state":state,"fingerprints":{r:sha(canonical(v)) for r,v in reports.items()}}
        assets.append(write_asset(out,"layout.krb",canonical(layout),{**meta,"kind":"sparse-layout"},recipients))
        return {"version":1,"type":"sparse-delta",**meta,"state":state,"files":assets}
    return publish_atomic(destination,build)
def decrypt_set(source,manifest,private,dest):
    paths={};other={};names=set()
    for item in manifest["files"]:
        name=item["name"]
        require(re.fullmatch(r"[a-z0-9-]+\.krb",name) and name not in names,"Invalid or duplicate asset")
        names.add(name);blob=(Path(source)/name).read_bytes()
        require(len(blob)==item["bytes"] and sha(blob)==item["sha256"],"Ciphertext damaged")
        head,payload=recover(blob,private)
        require({k:v for k,v in head.items() if k!="recipients"}==item["metadata"],"Manifest metadata differs")
        for k in ("cut_id","epoch","schema_digest"):
            require(head[k]==manifest[k],"Asset belongs to another cut")
        if manifest["type"]=="sparse-delta":require(head["anchor_sha256"]==manifest["anchor_sha256"] and head["captured_at"]==manifest["captured_at"],"Asset belongs to another checkpoint")
        raw=gzip.decompress(payload)
        if head["kind"]=="sparse-sqlite":
            role=head["role"];require(name==role+".krb" and role not in paths,"Invalid role")
            require(sha(raw)==head["file_sha256"],"SQLite bytes differ")
            p=dest/(role+".sqlite");p.write_bytes(raw)
            _,fp=stable(p);require(sha(canonical(fp))==head["fingerprint"] and fp["rows"]==head["rows"],"SQLite fingerprint differs")
            paths[role]=p
        else:other[head["kind"]]=json.loads(raw)
    return paths,other
def restore(anchor,anchor_digest,delta,private,destination):
    m,index=load_anchor_manifest(anchor,anchor_digest);d=json.loads((Path(delta)/"manifest.json").read_bytes())
    require(d["type"]=="sparse-delta" and d["version"]==1 and d["anchor_sha256"]==anchor_digest,"Wrong anchor")
    cfg=m["config"];validate_config(cfg)
    require(all(d[k]==m[k] for k in ("cut_id","epoch","schema_digest")),"Checkpoint cut differs")
    dest=Path(destination);require(not dest.exists(),"Restore target already exists")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sparse-restore-",dir=dest.parent) as tmp:
        out=Path(tmp)/"verified";out.mkdir()
        ap,extras=decrypt_set(anchor,m,private,out);dp,more=decrypt_set(delta,d,private,out)
        require("baseline" in ap and set(dp)==set(ROLES),"Missing physical roles")
        pack=[(v["metadata"],gzip.compress(canonical(v["packet"]))) for v in extras["sparse-archive-packets"]]
        recovered_index,report=archive_index(pack,{r:p for r,p in ap.items() if r!="baseline"})
        require(recovered_index==index and report==m["packet_report"],"Archive index or packets differ")
        with contextlib.closing(open_db(ap["baseline"])) as db:
            require(check_refs(db,index)==m["archive_refs"],"Baseline archive references differ")
        fps,state=delta_report(dp,cfg,index);layout=more["sparse-layout"]
        require(layout=={"config":cfg,"state":state,"fingerprints":{r:sha(canonical(v)) for r,v in fps.items()}} and state==d["state"],"Checkpoint layout differs")
        # Startup validation of the recovered physical set with exact same
        # runtime gate and role identities. No writes or external calls.
        clients={r:LocalDB(open_db(p)) for r,p in {"baseline":ap["baseline"],**dp}.items()}
        try:
            rt=Runtime(cfg,clients);require(not rt.gate.state()[1],"Restored owner not empty")
        finally:
            for c in clients.values():c.c.close()
        (out/"config.json").write_bytes(canonical(cfg))
        out.rename(dest)
    return {"physical_files":len(ap)+len(dp),"state":state,"archive_rows":report["unique_payloads"],"verified":True}
