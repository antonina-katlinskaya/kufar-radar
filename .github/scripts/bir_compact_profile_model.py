"""Offline, lossless profile packing experiment. No Cloudflare D1 calls.
Only a numeric aggregate report leaves the temporary restore directory.
"""
import gzip, hashlib, json, os, tempfile, itertools, re
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p

TABLE="kufar_profiles"
BLOCK_ROWS=128
SNAPSHOT_DATE="2026-12-18"
EXPECTED_REFS={"kufar_ads_live","kufar_bridge_seen_state","kufar_bridge_state","kufar_employee_profile_map","kufar_import_scans","kufar_profile_cycle_seen","kufar_reference_snapshot"}

def pack(rows):
    payload=json.dumps(rows,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()
    block=gzip.compress(payload,compresslevel=9,mtime=0)
    assert len(block)<40000,"Compressed block exceeds safe SQL hex payload target"
    assert [tuple(x) for x in json.loads(gzip.decompress(block))]==rows
    return block,hashlib.sha256(payload).hexdigest()

def setup(path,ddl,indexes,page_size):
    db=p.sqlite.connect(str(path))
    db.execute("PRAGMA page_size="+str(page_size))
    db.execute("PRAGMA auto_vacuum=FULL")
    db.execute("PRAGMA synchronous=OFF")
    db.execute(ddl)
    for sql in indexes:db.execute(sql)
    return db

def ref_inventory(db):
    db.execute("CREATE TEMP TABLE referenced_profiles(profile_id TEXT PRIMARY KEY) WITHOUT ROWID")
    cols=[]
    found=set()
    for typ,name,table,ddl in p.schema(db):
        if typ!="table" or table==TABLE:continue
        for col in db.execute("PRAGMA table_info("+p.q(table)+")"):
            c=col[1];norm=c.lower().replace("_","")
            if norm.endswith("profileid"):
                found.add(table);kind="profile_id"
            elif norm.endswith("accountid"):
                kind="account_id"
            else:continue
            field="r."+p.q(c)
            owner="p."+p.q(kind)
            # Count every explicit ID reference, not merely active ads.
            db.execute("INSERT OR IGNORE INTO referenced_profiles SELECT p.profile_id FROM "+p.q(table)+" r JOIN "+p.q(TABLE)+" p ON "+owner+"="+field+" WHERE "+field+" IS NOT NULL")
            cols.append({"table":table,"column":c,"matched_as":kind})
    assert EXPECTED_REFS<=found,"Known reference tables missing"
    # A market ad can retain the original seller account ID in raw_json even
    # after its profile_id was repaired to a verified numeric census profile.
    # Preserve any market profile whose account_id still appears in an ad payload.
    account_to_profile = {
        str(account): str(profile)
        for profile, account in db.execute(
            "SELECT profile_id,account_id FROM kufar_profiles WHERE account_id IS NOT NULL"
        )
    }
    json_account_refs = 0
    for (raw,) in db.execute("SELECT raw_json FROM kufar_ads_live WHERE raw_json IS NOT NULL"):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            raise RuntimeError("Cannot parse raw_json while checking profile references")
        account = value.get("account_id") if isinstance(value, dict) else None
        if account is not None and str(account) in account_to_profile:
            db.execute(
                "INSERT OR IGNORE INTO referenced_profiles(profile_id) VALUES(?)",
                (account_to_profile[str(account)],)
            )
            json_account_refs += 1
    cols.append({
        "table": "kufar_ads_live",
        "column": "raw_json.account_id",
        "matched_as": "account_id_json",
        "references_found": json_account_refs
    })
    return cols

def cold_predicate(old_only):
    cond="source='market_discovery' AND NOT EXISTS(SELECT 1 FROM referenced_profiles r WHERE r.profile_id=p.profile_id)"
    if old_only:
        # NULL or malformed dates are retained, not considered cold.
        cond+=" AND julianday(first_seen)<julianday('"+SNAPSHOT_DATE+"','-30 days') AND (last_seen IS NULL OR julianday(last_seen)<julianday('"+SNAPSHOT_DATE+"','-30 days'))"
    return "COALESCE(("+cond+"),0)"

def encode_identity(value):
    """Injective representation; do not normalize arbitrary or case-sensitive IDs."""
    if value is None:return None
    assert isinstance(value,str)
    if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",value):
        return b"u"+bytes.fromhex(value.replace("-",""))
    if re.fullmatch(r"[0-9a-f]{32}",value):
        return b"h"+bytes.fromhex(value)
    if re.fullmatch(r"0|[1-9][0-9]{0,17}",value):
        number=int(value)
        return b"n"+number.to_bytes(max(1,(number.bit_length()+7)//8),"big")
    return b"t"+value.encode("utf-8")

def decode_identity(value):
    if value is None:return None
    tag,data=value[:1],value[1:]
    if tag==b"u":
        h=data.hex()
        return "-".join((h[:8],h[8:12],h[12:16],h[16:20],h[20:]))
    if tag==b"h":return data.hex()
    if tag==b"n":return str(int.from_bytes(data,"big"))
    if tag==b"t":return data.decode("utf-8")
    raise ValueError("invalid identity tag")

def model(db,path,ddl,indexes,page_size,old_only,compact_keys=False,derived_key=False):
    assert not (compact_keys and derived_key)
    fields,keys,fingerprints,_=p.shape(db,TABLE)
    assert fields==fingerprints and keys==["rowid"], "Profile layout unexpectedly changed"
    idx_profile=fields.index("profile_id");idx_account=fields.index("account_id")
    cols=",".join("p."+p.q(x) for x in fields)
    insert="INSERT INTO "+p.q(TABLE)+"("+",".join(map(p.q,fields))+") VALUES("+",".join("?" for _ in fields)+")"
    cold=cold_predicate(old_only)
    if derived_key:
        cold+=" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)"
    target=setup(path,ddl,indexes,page_size)
    target.execute("CREATE TABLE compact_profile_blocks(block_id INTEGER PRIMARY KEY, payload BLOB NOT NULL, sha256 TEXT NOT NULL, row_count INTEGER NOT NULL)")
    if derived_key:
        target.execute("CREATE TABLE compact_profile_lookup(account_id TEXT PRIMARY KEY NOT NULL, block_id INTEGER NOT NULL, slot INTEGER NOT NULL) WITHOUT ROWID")
    elif compact_keys:
        target.execute("CREATE TABLE compact_profile_lookup(profile_id BLOB PRIMARY KEY NOT NULL, account_id BLOB, block_id INTEGER NOT NULL, slot INTEGER NOT NULL) WITHOUT ROWID")
        target.execute("CREATE UNIQUE INDEX compact_profile_account ON compact_profile_lookup(account_id) WHERE account_id IS NOT NULL")
    else:
        target.execute("CREATE TABLE compact_profile_lookup(profile_id TEXT PRIMARY KEY NOT NULL, account_id TEXT UNIQUE, block_id INTEGER NOT NULL, slot INTEGER NOT NULL) WITHOUT ROWID")
    encode=encode_identity if compact_keys else (lambda x:x)
    key_stats={"profile":{},"account":{}}
    hot=list(db.execute("SELECT "+cols+" FROM "+p.q(TABLE)+" p WHERE NOT ("+cold+") ORDER BY p.rowid"))
    # Conditions use nonnullable source/IDs; COALESCE date predicate in prior filter.
    target.executemany(insert,hot)
    cold_count=0;block_id=0;compressed_bytes=0;max_block=0
    cur=db.execute("SELECT "+cols+" FROM "+p.q(TABLE)+" p WHERE "+cold+" ORDER BY p.rowid")
    original=hashlib.sha256()
    while True:
        rows=list(itertools.islice(cur,BLOCK_ROWS))
        if not rows:break
        block_id+=1
        payload,digest=pack(rows)
        target.execute("INSERT INTO compact_profile_blocks VALUES(?,?,?,?)",(block_id,payload,digest,len(rows)))
        lookup=[(encode(r[idx_profile]),encode(r[idx_account]),block_id,slot) for slot,r in enumerate(rows)]
        if compact_keys:
            for r,entry in zip(rows,lookup):
                for label,j,k in (("profile",idx_profile,0),("account",idx_account,1)):
                    assert decode_identity(entry[k])==r[j]
                    typ=entry[k][:1].decode() if entry[k] is not None else "null"
                    key_stats[label][typ]=key_stats[label].get(typ,0)+1
        if derived_key:
            assert all(pid=="account:"+aid for pid,aid,_,_ in lookup)
            target.executemany("INSERT INTO compact_profile_lookup VALUES(?,?,?)",[(aid,bi,slot) for pid,aid,bi,slot in lookup])
        else:
            target.executemany("INSERT INTO compact_profile_lookup VALUES(?,?,?,?)",lookup)
        original.update(bytes.fromhex(digest))
        cold_count+=len(rows);compressed_bytes+=len(payload);max_block=max(max_block,len(payload))
    target.commit()
    assert target.execute("PRAGMA integrity_check").fetchone()==("ok",)
    assert list(p.ordered(target,TABLE,fields,keys))==hot
    restored=hashlib.sha256();restored_rows=0
    source_rows=db.execute("SELECT "+cols+" FROM "+p.q(TABLE)+" p WHERE "+cold+" ORDER BY p.rowid")
    for bid,payload,digest,n in target.execute("SELECT block_id,payload,sha256,row_count FROM compact_profile_blocks ORDER BY block_id"):
        uncompressed=gzip.decompress(payload)
        assert hashlib.sha256(uncompressed).hexdigest()==digest
        decoded=[tuple(x) for x in json.loads(uncompressed)]
        assert decoded==list(itertools.islice(source_rows,n))
        assert len(decoded)==n
        # Test every lookup entry's exact identity and position in the stored block.
        expected=[(r[idx_profile],r[idx_account],bid,i) for i,r in enumerate(decoded)]
        # Point queries use both uniqueness indexes, no unindexed per-block scans.
        for pid,aid,bi,slot in expected:
            if derived_key:
                assert pid=="account:"+aid
                assert target.execute("SELECT account_id,block_id,slot FROM compact_profile_lookup WHERE account_id=?",(pid[len("account:"):],)).fetchone()==(aid,bi,slot)
                assert target.execute("SELECT account_id,block_id,slot FROM compact_profile_lookup WHERE account_id=?",(aid,)).fetchone()==(aid,bi,slot)
            else:
                assert target.execute("SELECT profile_id,account_id,block_id,slot FROM compact_profile_lookup WHERE profile_id=?",(encode(pid),)).fetchone()==(encode(pid),encode(aid),bi,slot)
                if aid is not None:
                    assert target.execute("SELECT profile_id,block_id,slot FROM compact_profile_lookup WHERE account_id=?",(encode(aid),)).fetchone()==(encode(pid),bi,slot)
        restored.update(bytes.fromhex(digest));restored_rows+=n
    assert next(source_rows,None) is None
    assert restored.digest()==original.digest() and restored_rows==cold_count
    assert target.execute("SELECT COUNT(*) FROM compact_profile_lookup").fetchone()==(cold_count,)
    total=db.execute("SELECT COUNT(*) FROM "+p.q(TABLE)).fetchone()[0]
    assert len(hot)+cold_count==total,"Profile missing from split"
    result={"retained_profiles":len(hot),"archived_profiles":cold_count,"blocks":block_id,"compressed_payload_bytes":compressed_bytes,"max_block_bytes":max_block,"database_bytes_including_lookup_and_hot_indexes":p.size(target),"lossless_readback":True,"all_profile_and_account_lookups_verified":True}
    if derived_key:
        result["profile_identity_rule_verified"]="profile_id=account:+account_id; exceptions retained in original table"
    if compact_keys:
        result["key_encodings"]=key_stats
        result["account_query_plan"]=[x[3] for x in target.execute("EXPLAIN QUERY PLAN SELECT profile_id FROM compact_profile_lookup WHERE account_id=?",(b"t",))]
        assert any("compact_profile_account" in x for x in result["account_query_plan"])
    target.close()
    detail=p.page_details(path,[])
    if detail["available"]:result["page_breakdown"]=detail["by_table"]
    return result

def main():
    assert os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    raw=Path("backup/bir-backup.enc").read_bytes()
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp);db=p.sqlite.connect(str(root/"source.sqlite"));db.executescript(dump.decode());del dump
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        ddl=db.execute("SELECT sql FROM sqlite_schema WHERE name=?",(TABLE,)).fetchone()[0]
        indexes=[r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name=? AND sql IS NOT NULL ORDER BY name",(TABLE,))]
        page_size=db.execute("PRAGMA page_size").fetchone()[0]
        ref_cols=ref_inventory(db)
        groups=[dict(zip(("source","total","referenced","without_explicit_reference"),r)) for r in db.execute("SELECT p.source,COUNT(*),SUM(r.profile_id IS NOT NULL),SUM(r.profile_id IS NULL) FROM kufar_profiles p LEFT JOIN referenced_profiles r ON r.profile_id=p.profile_id GROUP BY p.source")]
        fields,keys,fp,_=p.shape(db,TABLE)
        baseline=setup(root/"baseline.sqlite",ddl,indexes,page_size)
        insert="INSERT INTO "+p.q(TABLE)+"("+",".join(map(p.q,fields))+") VALUES("+",".join("?" for _ in fields)+")"
        baseline.executemany(insert,p.ordered(db,TABLE,fields,keys));baseline.commit()
        assert p.digest(baseline,TABLE,fp,keys)==p.digest(db,TABLE,fp,keys)
        baseline_bytes=p.size(baseline);baseline.close()
        result={"source_sha256":b.SOURCE_HASH,"snapshot_date":SNAPSHOT_DATE,"reference_columns":ref_cols,"profile_groups":groups,"original_rebuilt_profile_db_bytes":baseline_bytes,"production_writes":0,"production_reads":0,"models":{}}
        variants=(("unreferenced_older_than_30_days",True,False,False),("all_unreferenced_market_profiles",False,False,False))
        if os.environ.get("PROFILE_MODEL_VARIANT")=="compact_keys":
            variants=(("unreferenced_older_than_30_days_compact_keys",True,True,False),("all_unreferenced_market_profiles_compact_keys",False,True,False))
        elif os.environ.get("PROFILE_MODEL_VARIANT")=="derived_key":
            variants=(("unreferenced_older_than_30_days_derived_key",True,False,True),("all_unreferenced_market_profiles_derived_key",False,False,True))
        for label,old_only,compact_keys,derived_key in variants:
            value=model(db,root/(label+".sqlite"),ddl,indexes,page_size,old_only,compact_keys,derived_key)
            value["saved_bytes_vs_same_schema_baseline"]=baseline_bytes-value["database_bytes_including_lookup_and_hot_indexes"]
            result["models"][label]=value
            print("PROFILE_MODEL",label,json.dumps(value),flush=True)
        db.close()
    result["remaining_gate"]="Worker integration: profile and account ownership lookups must query both layers; rehydrate before updates or new ads; validate references encoded in JSON and current production deltas. No deletion authorized."
    print("PROFILE_REPORT",json.dumps(result),flush=True)
    Path("compact-profile-model-report.json").write_text(json.dumps(result,indent=2))

if __name__=="__main__":main()
