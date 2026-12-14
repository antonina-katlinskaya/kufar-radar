"""Prepare exact, bounded clone batches from an independently restored SQLite image.

This module has no Cloudflare credentials or network mutations. It does not
authorize a target, reserve account quota, or switch any runtime. A target
must be separately approved, and complete D1 export/fingerprint verification
and a fresh catch-up are mandatory before it can be used as a rollback base.
"""
import contextlib,gzip,json,math,os,shutil,sqlite3,sys,tempfile
from pathlib import Path
from rehearsal.stage27.envelope import canonical,recover,sha,seal
from rehearsal.stage27.verify import database_fingerprint,q,unistr

SOURCE_TABLES={"bir_events","bir_excluded","bir_objects","bir_scans","kufar_ads_live",
"kufar_bridge_events","kufar_bridge_seen_state","kufar_bridge_state","kufar_employee_profile_map",
"kufar_import_scans","kufar_match_proposals","kufar_price_alert_queue","kufar_price_alert_state",
"kufar_profile_cycle_seen","kufar_profiles","kufar_reference_snapshot","service_state"}
MAX_ROWS=500
MAX_PACKET=4_000_000
MAX_STMT=100_000

def require(ok,message):
    if not ok:raise RuntimeError(message)

def literal(v):
    if v is None:return "NULL"
    if type(v) is int:return str(v)
    if type(v) is float and math.isfinite(v):return repr(v)
    if type(v) is str:
        # Preserve NULs and line separators without relying on a new
        # SQLite unistr() implementation in the import service.
        if any(ord(c)<32 for c in v):
            return "CAST(X'"+v.encode("utf8").hex()+"' AS TEXT)"
        return "'"+v.replace("'","''")+"'"
    if type(v) is bytes:return "X'"+v.hex()+"'"
    raise ValueError("Unsupported SQLite value")

def schema(db):
    rows=list(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' AND name<>'_cf_KV' ORDER BY type,name"))
    require({r[1] for r in rows if r[0]=="table"}==SOURCE_TABLES,"Unexpected table inventory")
    require(all(r[0] in ("table","index","trigger","view") for r in rows),"Unsupported schema")
    return rows

def prepare(db,output,recipients,snapshot):
    output=Path(output);require(not output.exists(),"Refuse to overwrite package")
    fp=database_fingerprint(db);require(sha(canonical(fp))==snapshot,"Source fingerprint mismatch")
    rows=schema(db)
    with tempfile.TemporaryDirectory(prefix="clone-package-",dir=output.parent) as tmp:
        out=Path(tmp)/"package";out.mkdir()
        files=[];total=0;max_stmt=0;oversize=0;write_estimate=0
        def emit(kind,table,statements,n,writes):
            nonlocal total,max_stmt,oversize,write_estimate
            # Each packet contains complete single-row SQL statements. Any
            # statement above the D1 ceiling is explicitly marked; no such
            # packet may be sent to /import without a bound-value conversion.
            raw=("\n".join(s.rstrip(";")+";" for s in statements)+"\n").encode("utf8")
            lengths=[len(s.encode("utf8"))+1 for s in statements]
            require(len(raw)<=MAX_PACKET,"Packet size exceeded")
            count=sum(x>MAX_STMT for x in lengths)
            max_stmt=max([max_stmt,*lengths]);oversize+=count
            i=len(files);name=f"{i:05d}.krb"
            meta=dict(kind="compact-clone-sql",phase=kind,table=table,ordinal=i,
                      source_fingerprint=snapshot,rows=n,estimated_row_writes=writes,
                      sql_sha256=sha(raw),oversized_statements=count)
            enc,head=seal(gzip.compress(raw,compresslevel=5),meta,recipients)
            (out/name).write_bytes(enc)
            files.append(dict(name=name,sha256=sha(enc),bytes=len(enc),metadata={k:v for k,v in head.items() if k!="recipients"}))
            total+=n;write_estimate+=writes
        # Do not install filtering triggers during historical data import.
        # All original indexes are retained, including implicit unique indexes.
        for phase in ("table","index"):
            for typ,name,t,sql in rows:
                if typ==phase:emit("schema",t,[sql],0,0)
        table_report={}
        with contextlib.closing(sqlite3.connect(str(Path(tmp)/"verified.sqlite"))) as target:
            target.create_function("unistr",1,unistr,deterministic=True)
            for typ in ("table","index"):
                for k,n,t,s in rows:
                    if k==typ:target.execute(s)
            for table in sorted(SOURCE_TABLES):
                cols=list(db.execute("PRAGMA table_info("+q(table)+")"))
                pk=[c[1] for c in sorted((c for c in cols if c[5]),key=lambda c:c[5])]
                require(pk,"Missing deterministic primary key")
                indexes=len(list(db.execute("PRAGMA index_list("+q(table)+")")))
                ddl=next(r[3] for r in rows if r[0]=="table" and r[1]==table)
                unit=1+indexes+int("AUTOINCREMENT" in ddl.upper())
                prefix="INSERT INTO "+q(table)+"("+",".join(q(c[1]) for c in cols)+") VALUES("
                buf=[];size=0;count=0
                def flush():
                    nonlocal buf,size
                    if not buf:return
                    emit("rows",table,buf,len(buf),len(buf)*unit)
                    # Validate the actual generated SQL, not a parallel
                    # representation of the data. Local only.
                    for s in buf:target.execute(s)
                    target.commit();buf=[];size=0
                for row in db.execute("SELECT * FROM "+q(table)+" ORDER BY "+",".join(q(c) for c in pk)):
                    stmt=prefix+",".join(literal(v) for v in row)+")"
                    n=len(stmt.encode("utf8"))+2
                    require(n<=MAX_PACKET,"Single record exceeds packet capacity")
                    if buf and (len(buf)>=MAX_ROWS or size+n>MAX_PACKET):flush()
                    buf.append(stmt);size+=n;count+=1
                flush()
                require(count==fp["tables"][table]["rows"],"Row count drift")
                table_report[table]=dict(rows=count,indexes=indexes,estimated_row_writes=count*unit)
            seq=fp["sequences"]
            if seq:
                statements=["DELETE FROM sqlite_sequence"]
                statements.extend("INSERT INTO sqlite_sequence(name,seq) VALUES("+literal(k)+","+literal(v)+")" for k,v in sorted(seq.items()))
                emit("sequences",None,statements,0,len(statements))
                for s in statements:target.execute(s)
            for typ in ("view","trigger"):
                for k,n,t,s in rows:
                    if k==typ:
                        emit("final_schema",t,[s],0,0);target.execute(s)
            target.commit()
            require(database_fingerprint(target)==fp,"Exact SQL reconstruction differs")
        require(total==fp["rows"],"Incomplete seed")
        result=dict(version=1,type="compact-clone-package",source_fingerprint=snapshot,source_rows=total,
                    source_bytes=db.execute("PRAGMA page_count").fetchone()[0]*db.execute("PRAGMA page_size").fetchone()[0],
                    packets=len(files),max_statement_bytes=max_stmt,oversized_statements=oversize,
                    estimated_query_row_writes=write_estimate,table_report=table_report,files=files,
                    local_reconstruction_verified=True,cloudflare_writes=0,authorized_to_activate=False)
        (out/"manifest.json").write_bytes(canonical(result))
        out.rename(output)
        return result

def main():
    from rehearsal.stage27 import recover_windows as win
    tag="bir-stage29-compact-recovery-49397214861"
    digest="715df9abe6f41b865edad31b20e896faab0195824b7a3edfe4b75c5da1652540"
    root=win.ROOT/tag
    require(shutil.disk_usage(root).free>2_000_000_000,"Insufficient local disk space")
    raw=(root/"manifest.json").read_bytes();require(sha(raw)==digest,"Wrong recovery manifest")
    m=json.loads(raw);item=next(x for x in m["files"] if x["name"]=="baseline.krb")
    blob=(root/"baseline.krb").read_bytes();require(sha(blob)==item["sha256"],"Wrong ciphertext")
    head,payload=recover(blob,win.load_private_key())
    require({k:v for k,v in head.items() if k!="recipients"}==item["metadata"],"Wrong source metadata")
    image=gzip.decompress(payload);require(sha(image)==head["file_sha256"],"Wrong SQLite bytes")
    recipients=json.loads(Path("rehearsal/stage27/recipients.json").read_text())["recipients"]
    with tempfile.TemporaryDirectory(prefix="clone-source-",dir=win.ROOT) as tmp:
        p=Path(tmp)/"source.sqlite";p.write_bytes(image);del image,blob,payload
        with contextlib.closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            db.create_function("unistr",1,unistr,deterministic=True)
            out=win.ROOT/(tag+"-import-package")
            r=prepare(db,out,recipients,m["source_fingerprint"])
    print("COMPACT_IMPORT_PACKAGE",json.dumps({k:v for k,v in r.items() if k not in ("files","table_report")},sort_keys=True),flush=True)

if __name__=="__main__":main()
