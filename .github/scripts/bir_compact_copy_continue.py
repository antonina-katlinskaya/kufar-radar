"""Continue the exact isolated Bir snapshot after grouped cold profiles.
No production query, mutation, deployment, trigger installation, or binding switch.
The existing manifest hashes remain authoritative for ordinary tables.
Only the unarchived profile suffix gets deterministic new part IDs/hashes.
"""
import collections, gzip, hashlib, itertools, json, os, tempfile
from pathlib import Path
from datetime import datetime, timezone
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m
from bir_profile_archive_pilot import ARCHIVE_OBJECTS, verify_archive_inventory
from bir_profile_archive_batch import read_marks, source_blocks, pack_marks, inventory
from bir_profile_bucket_batch import BUCKET_OBJECTS, BUCKETS, marks, bucket_inventory, make_blocks, mark
from bir_profile_bucket_model import fingerprint

PROFILE="kufar_profiles"
ADS="kufar_ads_live"
METER={"reads":0,"writes":0}
ORIGINAL_QUERY=b.query
ORIGINAL_IMPORT=b.import_native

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


def metered_query(sql, params=()):
    result=ORIGINAL_QUERY(sql,params)
    for k in METER:METER[k]+=int(result["meta"]["rows_"+("read" if k=="reads" else "written")])
    return result

def metered_import(sql):
    result=ORIGINAL_IMPORT(sql)
    for k in METER:METER[k]+=int(result["rows_"+("read" if k=="reads" else "written")])
    return result

def allowed(writes,reads):
    # Include local use in addition to analytics (which may lag or already include it).
    b.WRITE_BUDGET=METER["writes"]+writes+500
    b.READ_BUDGET=METER["reads"]+reads+2000
    return b.quota()

def report(status, **data):
    out=dict(status=status,production_writes=0,candidate_usage=METER.copy(),**data)
    print("COMPACT_CONTINUATION",json.dumps(out),flush=True)
    Path("compact-continuation-report.json").write_text(json.dumps(out,indent=2))
    return out

def insert_lines(table,fields,rows):
    prefix="INSERT INTO "+p.q(table)+"("+",".join(map(p.q,fields))+") VALUES("
    lines=[prefix+",".join(map(p.literal,r))+")" for r in rows]
    assert all(len((s+";").encode())<=p.MAX_SQL_BYTES for s in lines)
    return lines

def make_part(part_id,table,fields,rows,nidx):
    lines=insert_lines(table,fields,rows)
    return {"part":part_id,"stage":"data","table":table,"rows":len(rows),
            "estimated_row_and_index_writes":len(rows)*(1+nidx),
            "sha256":b.sha(b.sql_bytes(lines))}

def profile_plan(db,manifest,direct,grouped):
    """Reconstruct old plus appended archive blocks; emit only retained hot profiles."""
    assert len(grouped)==BUCKETS and all(r["verified"]==1 for r in grouped)
    assert direct and all(r["verified"]==1 for r in direct)
    m.ref_inventory(db)
    fields,keys,fp,nidx=p.shape(db,PROFILE)
    assert fields==fp==["rowid","profile_id","account_id","company","contact_names","profile_url","source","enabled","first_seen","last_seen"]
    first=next(x for x in manifest["parts"] if x["stage"]=="data" and x["table"]==PROFILE)
    prefix=list(itertools.islice(p.ordered(db,PROFILE,fields,keys),first["rows"]))
    assert len(prefix)==1600 and make_part(first["part"],PROFILE,fields,prefix,nidx)["sha256"]==first["sha256"]
    cutoff=prefix[-1][0]
    direct_count=sum(r["row_count"] for r in direct)
    # The existing direct archive is the first exact old-only source prefix.
    direct_source=list(source_blocks(db,fields,cutoff,len(direct)))
    assert len(direct_source)==len(direct)
    for block,expected in zip(direct_source,direct,strict=True):
        assert pack_marks(block,1)==expected
    cols=",".join("p."+p.q(c) for c in fields)
    old_pred=m.cold_predicate(True)+" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)"
    old_rows=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE ("+old_pred+") AND p.rowid>? ORDER BY p.rowid",(cutoff,)))
    old_group_rows=old_rows[direct_count:]
    old_groups=collections.defaultdict(list)
    for r in old_group_rows:
        old_groups[fingerprint(r[2])[0]].append(r)
    old_blocks={i:make_blocks(old_groups[i]) for i in range(BUCKETS)}
    assert sum(len(block[1]) for blocks in old_blocks.values() for block in blocks)==len(old_group_rows)
    # Extend each existing bucket with the all-unreferenced rows not already
    # present in the old-only archive. Existing block numbers remain immutable.
    all_pred=m.cold_predicate(False)+" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)"
    all_rows=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE ("+all_pred+") AND p.rowid>? ORDER BY p.rowid",(cutoff,)))
    old_ids={r[1] for r in old_rows}
    extras=[r for r in all_rows if r[1] not in old_ids]
    extra_groups=collections.defaultdict(list)
    for r in extras:
        extra_groups[fingerprint(r[2])[0]].append(r)
    archived_blocks={}
    for i in range(BUCKETS):
        appended=[]
        for number,block in enumerate(make_blocks(extra_groups[i]),start=len(old_blocks[i])):
            appended.append((number,*block[1:]))
        archived_blocks[i]=old_blocks[i]+appended
        assert grouped[i]==mark(i,archived_blocks[i],direct_count,1)
    archived=len(all_rows)
    assert direct_count+sum(r["row_count"] for r in grouped)==archived
    # Prefix stays hot by design. Everything else eligible is in the verified archive.
    hot_pred="("+all_pred+")"
    cursor=db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE NOT COALESCE("+hot_pred+",0) AND p.rowid>? ORDER BY p.rowid",(cutoff,))
    parts=[first];batches={first["part"]:prefix}
    capacity=p.PART_BUDGET//(1+nidx)
    base=max(x["part"] for x in manifest["parts"])+1
    for offset in itertools.count():
        rows=list(itertools.islice(cursor,capacity))
        if not rows:break
        part=make_part(base+offset,PROFILE,fields,rows,nidx)
        parts.append(part);batches[part["part"]]=rows
    total=db.execute("SELECT COUNT(*) FROM kufar_profiles").fetchone()[0]
    assert sum(x["rows"] for x in parts)+archived==total
    return parts,batches,archived

def prepared_part(db,parts,part,profiles):
    table=part["table"]
    fields,keys,fp,nidx=p.shape(db,table)
    if table==PROFILE:
        rows=profiles[part["part"]];expected=rows
        assert fields==fp
    else:
        offset=sum(x["rows"] for x in parts if x["table"]==table and x["part"]<part["part"])
        clause=" ORDER BY "+",".join(map(p.q,keys))+" LIMIT ? OFFSET ?"
        def select(cols):
            return list(db.execute("SELECT "+",".join(map(p.q,cols))+" FROM "+p.q(table)+clause,(part["rows"],offset)))
        rows,expected=select(fields),select(fp)
    lines=insert_lines(table,fields,rows)
    assert len(rows)==len(expected)==part["rows"]
    assert b.sha(b.sql_bytes(lines))==part["sha256"]
    assert part["estimated_row_and_index_writes"]==len(rows)*(1+nidx)
    return table,keys,fp,lines,expected

def key_clause(keys,op):
    assert op in (">",">=","<=")
    marks=",".join("?" for _ in keys)
    if len(keys)==1:return p.q(keys[0])+op+"?"
    return "("+",".join(map(p.q,keys))+")"+op+"("+marks+")"

def verify_range(prepared,empty=False):
    table,keys,fp,_,expected=prepared
    positions=[fp.index(k) for k in keys]
    def values(row):return tuple(row[i] for i in positions)
    first,last=values(expected[0]),values(expected[-1])
    # Include values, key order, and multiplicity. Page by the actual PK, never OFFSET remotely.
    aliases=["c"+str(i) for i in range(len(fp))]
    columns=",".join(p.q(c)+" AS "+p.q(a) for c,a in zip(fp,aliases))
    order=" ORDER BY "+",".join(map(p.q,keys))
    prefix="SELECT "+columns+" FROM "+p.q(table)+" WHERE "
    # Keep readback exact but avoid thousands of tiny round trips for short rows.
    page_size=20
    if b.paid_window(datetime.now(timezone.utc)):
        largest=max(len(json.dumps(row,ensure_ascii=True,default=str).encode()) for row in expected)
        page_size=max(20,min(200,120000//max(1,largest)))
    prev=None;got=[]
    while True:
        lower=first if prev is None else prev
        where=key_clause(keys,">=" if prev is None else ">")+" AND "+key_clause(keys,"<=")
        rs=b.query(prefix+where+order+" LIMIT "+str(page_size),lower+last)["results"]
        rows=[tuple(x[a] for a in aliases) for x in rs]
        if empty:
            assert not rows,"Unledgered candidate rows in next part"
            return
        assert rows==expected[len(got):len(got)+len(rows)],"Exact snapshot range differs"
        got+=rows
        if not rows or len(rows)<page_size:break
        prev=values(rows[-1])
    assert got==expected,"Incomplete or extra rows in candidate range"

def next_candidates(parts,ledger,costs=None):
    done={r[0] for r in ledger}
    pending=[r[0] for r in ledger if r[3].startswith(PENDING)]
    byid={x["part"]:x for x in parts}
    if pending:return [(byid[min(pending)],True)]
    order=[ADS,PROFILE,"bir_objects","bir_excluded","bir_lossless_position","kufar_bridge_seen_state","kufar_bridge_state","kufar_employee_profile_map","kufar_price_alert_queue","kufar_price_alert_state","kufar_profile_cycle_seen","kufar_reference_snapshot","service_state","bir_events","bir_scans","kufar_match_proposals","kufar_import_scans","kufar_bridge_events"]
    assert set(order)=={x["table"] for x in parts}
    result=[]
    for table in order:
        unfinished=next((x for x in parts if x["table"]==table and x["part"] not in done),None)
        if unfinished:result.append((unfinished,False))
    # When a full part cannot fit, try the lowest-cost next parts of other tables.
    # Never skip a part inside one table; never bypass pending verification.
    return result[:1]+sorted(result[1:],key=lambda x:costs[x[0]["part"]] if costs else x[0]["estimated_row_and_index_writes"])

def select_next(parts,ledger):
    candidates=next_candidates(parts,ledger)
    return candidates[0] if candidates else (None,False)

def packed_hot_gate(db, parts, profiles, archived, remote):
    # Prove the complementary two compressed datasets and hot batches still
    # match the immutable source. Do not begin ordinary tables until complete.
    import bir_ads_packed_candidate_copy as a
    from bir_compact_hot_copy import LEDGER, CHUNK
    assert archived==240622
    assert ("table",LEDGER,LEDGER) in remote
    af,ak,ap,an=p.shape(db,ADS)
    ads=list(p.ordered(db,ADS,af,ak))
    packed,cold,hot=a.make_plan(ads,af)
    batches=[packed[i:i+a.BATCH] for i in range(0,len(packed),a.BATCH)]
    cols=("batch_id","source_sha256","batch_sha256","block_count","index_count","ad_count","verified")
    got=b.query("SELECT "+",".join(cols)+" FROM "+a.LEDGER+" ORDER BY batch_id")["results"]
    assert [tuple(r[k] for k in cols) for r in got]==[a.descriptor(i,batch,1) for i,batch in enumerate(batches)]
    assert cold==12519 and hot==13978
    assert b.query("SELECT COUNT(*) AS n,COALESCE(SUM(row_count),0) AS ads FROM "+a.BLOCK)["results"]==[{"n":1393,"ads":cold}]
    assert b.query("SELECT COUNT(*) AS n,COALESCE(SUM(archived_count),0) AS ads FROM "+a.INDEX)["results"]==[{"n":18,"ads":cold}]
    pf,pk,pp,pn=p.shape(db,PROFILE)
    assert af==ap and pf==pp
    pending_profiles=[r for part in parts if part["table"]==PROFILE and part["rows"]!=0 for r in profiles[part["part"]]][1600:]
    pending_ads=[r for r in ads[a.PREFIX:] if r[af.index("present")]==1]
    assert len(pending_profiles)==5647 and len(pending_ads)==13978
    expected=[]
    for table,fields,rows in ((PROFILE,pf,pending_profiles),(ADS,af,pending_ads)):
        for start in range(0,len(rows),CHUNK):
            part=rows[start:start+CHUNK]
            expected.append((len(expected),table,b.sha(b.sql_bytes(insert_lines(table,fields,part))),len(part),b.SOURCE_HASH,1))
    cols=("batch_id","table_name","batch_sha256","row_count","source_sha256","verified")
    got=[tuple(r[k] for k in cols) for r in b.query("SELECT "+",".join(cols)+" FROM "+LEDGER+" ORDER BY batch_id")["results"]]
    assert len(got)<=len(expected) and all(r in (expected[i],(*expected[i][:-1],0)) for i,r in enumerate(got))
    if got!=expected:
        return None
    assert b.query("SELECT COUNT(*) AS n FROM "+PROFILE)["results"]==[{"n":1600+len(pending_profiles)}]
    assert b.query("SELECT COUNT(*) AS n FROM "+ADS)["results"]==[{"n":a.PREFIX+len(pending_ads)}]
    return cold+len(pending_ads)+len(pending_profiles)

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    remaining_mode=os.environ.get("COMPACT_REMAINING_ONLY")=="1"
    paid=b.paid_window(datetime.now(timezone.utc))
    max_parts=int(os.environ.get("COMPACT_MAX_PARTS","4")) if paid else min(6,int(os.environ.get("COMPACT_MAX_PARTS","4")))
    assert 1<=max_parts<=(128 if remaining_mode and paid else 6)
    b.query=metered_query;b.import_native=metered_import
    target=b.api();assert target["name"]==b.TARGET_NAME and target["uuid"]==b.TARGET
    assert target["file_size"]<450_000_000
    validate_only=os.environ.get("COMPACT_VALIDATE_ONLY","0")=="1"
    if not allowed(0,60000):return report("quota_stop_before_restore")
    raw=Path("backup/bir-backup.enc").read_bytes();manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"));del raw
    with tempfile.TemporaryDirectory() as tmp:
        db=p.sqlite.connect(str(Path(tmp)/"source.sqlite"));db.executescript(dump.decode());del dump
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        _,_,_,objects,_=b.prepare(db,manifest)
        remote={(r["type"],r["name"],r["tbl_name"]) for r in b.query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]}
        expected_objects=objects|ARCHIVE_OBJECTS|BUCKET_OBJECTS
        if remaining_mode:
            import bir_ads_packed_candidate_copy as a
            from bir_compact_hot_copy import LEDGER
            expected_objects=expected_objects|{("table",t,t) for t in a.DDL}
            if remote==expected_objects:
                return report("waiting_hot_copy")
            expected_objects.add(("table",LEDGER,LEDGER))
        assert remote==expected_objects,"Candidate schema not as expected"
        verify_archive_inventory()
        direct=read_marks();inventory(direct)
        grouped=marks();bucket_inventory(grouped,sum(r["row_count"] for r in direct))
        profile_parts,profiles,archived=profile_plan(db,manifest,direct,grouped)
        parts=[x for x in manifest["parts"] if x["stage"]=="data" and x["table"]!=PROFILE]+profile_parts
        assert len({x["part"] for x in parts})==len(parts)
        tables=[x["table"] for x in manifest["tables"]]
        planned={t:sum(x["rows"] for x in parts if x["table"]==t) for t in tables}
        assert sum(planned.values())+archived==manifest["source_rows"]
        ledger=read_ledger();sums=validate_ledger(ledger,parts,tables)
        complementary=0
        if remaining_mode:
            assert sums[PROFILE]==1600 and sums[ADS]==24000
            complementary=packed_hot_gate(db,profile_parts,profiles,archived,remote)
            if complementary is None:
                return report("waiting_hot_copy")
        # SQLite AUTOINCREMENT may add a sqlite_sequence write for every insert.
        # The original manifest counted row/index keys but omitted this overhead.
        autoincrement={r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND upper(sql) LIKE '%AUTOINCREMENT%'")}
        costs={x["part"]:x["estimated_row_and_index_writes"]+2+(x["rows"] if x["table"] in autoincrement else 0) for x in parts}
        done={r[0] for r in ledger if not r[3].startswith(PENDING)}
        eligible=[x for x in parts if not remaining_mode or x["table"] not in (PROFILE,ADS)]
        remaining_model=sum(costs[x["part"]] for x in eligible if x["part"] not in done)
        if validate_only:
            verified=sum(r[4] for r in ledger if not r[3].startswith(PENDING))+archived+complementary
            return report("validated_remaining_plan",snapshot_rows=manifest["source_rows"],verified_snapshot_rows=verified,archived_profiles=archived,remaining_snapshot_rows=manifest["source_rows"]-verified,remaining_write_model=remaining_model,planned_tables=planned,loaded_tables=sums)
        completed=[];status="batch_complete"
        for _ in range(max_parts):
            candidates=next_candidates(parts,ledger)
            if remaining_mode:
                candidates=[(part,pending) for part,pending in candidates if part["table"] not in (PROFILE,ADS)]
            if not candidates:
                # A snapshot is only complete after total-count verification.
                # Allow a later run if the read reserve does not permit the full audit.
                if not allowed(0,sum(planned.values())+10000):
                    status="snapshot_loaded_count_audit_deferred";break
                for t,n in planned.items():
                    if remaining_mode and t in (PROFILE,ADS):continue
                    assert b.query("SELECT COUNT(*) AS n FROM "+p.q(t))["results"]==[{"n":n}]
                status="snapshot_rows_verified";break
            selected=None
            for option,is_pending in candidates:
                cost=2 if is_pending else costs[option["part"]]
                if allowed(cost,3*option["rows"]+10000):
                    selected=(option,is_pending,cost);break
                # Remaining candidates are sorted in ascending cost. If smallest
                # also cannot fit, larger ones cannot safely fit this measurement.
                if option is not candidates[0][0]:break
            if selected is None:
                status="quota_stop";break
            part,pending,cost=selected
            prepared=prepared_part(db,parts,part,profiles)
            if not pending:
                verify_range(prepared,empty=True)
                # Check again after the preparatory range read, before any mutation.
                if not allowed(cost,3*part["rows"]+10000):
                    status="quota_stop";break
                lines=prepared[3]+["INSERT INTO bir_compact_copy_progress VALUES("+",".join(map(p.literal,descriptor(part,True)))+")"]
                print("COMPACT_IMPORT",json.dumps({"part":part["part"],"table":part["table"],"rows":part["rows"],"write_model":cost}),flush=True)
                meta=b.import_native(b.sql_bytes(lines))
                print("COMPACT_IMPORT_META",json.dumps({k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")}),flush=True)
                assert meta["rows_written"]<=cost-1,"Native import exceeded conservative write model; resume pending verification"
                assert read_ledger()==sorted(ledger+[descriptor(part,True)])
            verify_range(prepared)
            ack=b.query("UPDATE bir_compact_copy_progress SET prefix_sha256=part_sha256 WHERE part_id=? AND prefix_sha256=?",(part["part"],PENDING+part["sha256"]))
            assert ack["meta"]["changes"]==1
            expected=sorted([r for r in ledger if r[0]!=part["part"]]+[descriptor(part)])
            assert read_ledger()==expected
            ledger=expected
            sums=validate_ledger(ledger,parts,tables)
            completed.append({"part":part["part"],"table":part["table"],"rows":part["rows"]})
            print("COMPACT_VERIFIED",json.dumps({"part":part["part"],"usage":METER,"rows":part["rows"]}),flush=True)
            assert b.api()["file_size"]<450_000_000
        verified=sum(r[4] for r in ledger if not r[3].startswith(PENDING))+archived+complementary
        return report(status,new_verified_parts=completed,snapshot_rows=manifest["source_rows"],
                      verified_snapshot_rows=verified,archived_profiles=archived,planned_tables=planned,
                      loaded_tables=sums,remaining_snapshot_rows=manifest["source_rows"]-verified,
                      candidate_size=b.api()["file_size"],remaining_write_model=sum(costs[x["part"]] for x in eligible if x["part"] not in {r[0] for r in ledger if not r[3].startswith(PENDING)}),live_catchup_and_cutover="not_started")
if __name__=="__main__":main()
