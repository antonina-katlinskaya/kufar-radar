"""Offline staged replay of a verified Bir backup. No Cloudflare requests.
Never point this script at production. Raw SQL parts exist only in local temp.
"""
import argparse
import gzip
import hashlib
import json
import math
import os
import sqlite3 as std_sqlite
import tempfile
from pathlib import Path

try:
    import pysqlite3 as sqlite
except ImportError:
    sqlite = std_sqlite

PART_BUDGET = 8000  # planned base + index maintenance rows, NOT a quota authorization
MAX_SQL_BYTES = 100_000


def q(name):
    return '"' + name.replace('"', '""') + '"'


def literal(v):
    if v is None:
        return "NULL"
    if isinstance(v, bytes):
        return "X'" + v.hex() + "'"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            if math.isnan(v):
                raise ValueError("Unexpected NaN in SQLite")
            return "-9e999" if v < 0 else "9e999"
        return repr(v)
    if isinstance(v, str):
        # Avoid NUL truncation and ensure statements remain one physical line.
        if any(ord(c) < 32 for c in v):
            return "CAST(X'" + v.encode().hex() + "' AS TEXT)"
        return "'" + v.replace("'", "''") + "'"
    raise TypeError(type(v).__name__)


def size(db):
    return db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]


def schema(db):
    return list(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema "
                           "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"))


def shape(db, table):
    info = list(db.execute("PRAGMA table_xinfo(" + q(table) + ")"))
    if any(r[6] == 1 for r in info):
        raise RuntimeError("Virtual / hidden-column table is unsupported")
    all_cols = [r[1] for r in info]
    writable = [r[1] for r in info if r[6] == 0]
    pk = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r:r[5])]
    indexes = list(db.execute("PRAGMA index_list(" + q(table) + ")"))
    ddl = db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
    without_rowid = any(r[1] == table and r[4] for r in db.execute("PRAGMA table_list"))
    # INTEGER PRIMARY KEY normally aliases rowid. A separately indexed PK does not.
    aliases = len(pk) == 1 and any(r[1] == pk[0] and r[2].upper() == "INTEGER" for r in info) and not any(r[3] == "pk" for r in indexes)
    rowid = None
    if not without_rowid:
        rowid = next((name for name in ("rowid", "_rowid_", "oid") if name.lower() not in {c.lower() for c in all_cols}), None)
        if rowid is None:
            raise RuntimeError("All implicit rowid aliases are shadowed")
    # WITHOUT ROWID uses its primary key as table storage (not an extra index).
    nindexes = sum(not (without_rowid and i[3] == "pk") for i in indexes)
    keys = [rowid] if rowid else pk
    if not keys:
        raise RuntimeError("No stable table order")
    fields = ([rowid] if rowid and not aliases else []) + writable
    return fields, keys, ([rowid] if rowid else []) + all_cols, nindexes


def ordered(db, table, fields, keys):
    return db.execute("SELECT " + ",".join(map(q, fields)) + " FROM " + q(table) +
                      " ORDER BY " + ",".join(map(q, keys)))


def digest(db, table, fields, keys):
    h = hashlib.sha256()
    count = 0
    for row in ordered(db, table, fields, keys):
        b = repr(row).encode()
        h.update(len(b).to_bytes(8, "big"))
        h.update(b)
        count += 1
    return count, h.hexdigest()


def page_details(path, objects):
    # The restoration driver may lack dbstat. Standard Python SQLite often has it.
    for driver in (std_sqlite, sqlite):
        try:
            with driver.connect("file:" + str(path) + "?mode=ro", uri=True) as stat:
                data = list(stat.execute("SELECT name,SUM(pgsize),SUM(unused) FROM dbstat GROUP BY name"))
                owners = dict(stat.execute("SELECT name,tbl_name FROM sqlite_schema"))
                totals = {}
                for n, pg, unused in data:
                    owner = owners.get(n, n)
                    value = totals.setdefault(owner, {"page_bytes": 0, "unused_page_bytes": 0})
                    value["page_bytes"] += pg
                    value["unused_page_bytes"] += unused
                return {"available": True, "by_table": totals}
        except Exception:
            pass
    return {"available": False}


def replay(source_path, destination_path, parts_dir):
    """Generate numbered SQL parts and replay exactly those parts into a fresh local DB."""
    source = sqlite.connect(str(source_path))
    dest = sqlite.connect(str(destination_path))
    dest.execute("PRAGMA page_size=" + str(source.execute("PRAGMA page_size").fetchone()[0]))
    dest.execute("PRAGMA auto_vacuum=FULL")
    dest.execute("PRAGMA foreign_keys=OFF")
    dest.execute("PRAGMA synchronous=OFF")  # disposable local file; each part is still atomic
    assert source.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    original_schema = schema(source)
    assert not any(typ=="table" and ddl and "CREATE VIRTUAL TABLE" in ddl.upper() for typ,n,tbl,ddl in original_schema)
    tables = [n for typ,n,tbl,ddl in original_schema if typ=="table"]
    foreign_keys = [t for t in tables if list(source.execute("PRAGMA foreign_key_list("+q(t)+")"))]
    if foreign_keys:
        raise RuntimeError("Foreign-key import ordering requires dedicated migration design: "+",".join(foreign_keys))
    parts = []
    def apply(stage, table, lines, rows=0, estimated_writes=0):
        sql = (";\n".join(x.rstrip().rstrip(";") for x in lines)+";\n").encode()
        if not lines:
            return
        # Check individually, not against aggregate import-file length.
        if any(len((x.rstrip().rstrip(";")+";").encode()) > MAX_SQL_BYTES for x in lines):
            raise RuntimeError("D1 SQL statement length exceeded in "+str(table))
        n = len(parts) + 1
        path = parts_dir / ("part-%04d.sql"%n)
        path.write_bytes(sql)
        dest.executescript("BEGIN;\n" + sql.decode() + "COMMIT;\n")
        dest.commit()
        parts.append({"part":n,"stage":stage,"table":table,"rows":rows,
                      "estimated_row_and_index_writes":estimated_writes,
                      "sql_bytes":len(sql),"sha256":hashlib.sha256(sql).hexdigest()})
    for typ,n,tbl,ddl in original_schema:
        if typ=="table":
            apply("schema",n,[ddl])
    for typ,n,tbl,ddl in original_schema:
        if typ=="index" and ddl:
            apply("empty_index",tbl,[ddl])
    results = []
    for table in tables:
        fields, keys, fingerprint_fields, nindexes = shape(source, table)
        cost = 1+nindexes
        capacity=max(1, PART_BUDGET//cost)
        prefix="INSERT INTO "+q(table)+"("+",".join(map(q,fields))+") VALUES("
        lines=[]
        count=0
        for row in ordered(source, table, fields, keys):
            lines.append(prefix+",".join(literal(v) for v in row)+")")
            if len(lines)==capacity:
                apply("data",table,lines,len(lines),len(lines)*cost)
                count+=len(lines);lines=[]
        if lines:
            apply("data",table,lines,len(lines),len(lines)*cost)
            count+=len(lines)
        expected = digest(source,table,fingerprint_fields,keys)
        actual = digest(dest,table,fingerprint_fields,keys)
        assert expected == actual and expected[0]==count, "Table fingerprint mismatch: "+table
        print("REPLAYED", table, count, flush=True)
        results.append({"table":table,"rows":count,"indexes_per_row_upper_model":nindexes,
                        "estimated_row_and_index_writes":count*cost,"snapshot_sha256":expected[1]})
    # Triggers are installed only after data replay: prevents synthetic history.
    for typ,n,tbl,ddl in original_schema:
        if typ in ("view","trigger") and ddl:
            apply(typ,tbl,[ddl])
    has_sequence=source.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone()
    if has_sequence:
        seqs=list(source.execute("SELECT name,seq FROM sqlite_sequence ORDER BY name"))
        lines=["DELETE FROM sqlite_sequence"]
        lines += ["INSERT INTO sqlite_sequence(name,seq) VALUES("+literal(n)+","+literal(s)+")" for n,s in seqs]
        apply("sequence",None,lines,0,2*len(seqs))
        assert list(dest.execute("SELECT name,seq FROM sqlite_sequence ORDER BY name"))==seqs
    assert original_schema == schema(dest), "Schema mismatch"
    assert dest.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not list(dest.execute("PRAGMA foreign_key_check"))
    for typ,n,tbl,ddl in original_schema:
        if typ=="view":
            # Compare view definitions, not time-sensitive runtime results.
            assert dest.execute("SELECT sql FROM sqlite_schema WHERE name=?", (n,)).fetchone()==(ddl,)
    source_sizes=page_details(source_path,original_schema)
    dest_sizes=page_details(destination_path,original_schema)
    report={"verified_local_replay":True,"source_bytes":size(source),"replayed_bytes":size(dest),
            "source_rows":sum(t["rows"] for t in results),"tables_count":len(tables),
            "part_budget_model":PART_BUDGET,
            "estimated_row_and_index_writes":sum(p["estimated_row_and_index_writes"] for p in parts),
            "part_count":len(parts),"data_parts":sum(p["stage"]=="data" for p in parts),
            "tables":results,"parts":parts,"source_pages":source_sizes,"candidate_pages":dest_sizes,
            "checks":{"schema":True,"all_row_values_and_snapshot_rowids":True,
                      "autoincrement_sequences":True,"sqlite_integrity":True},
            "production_reads":0,"production_writes":0,
            "remote_import_performed":False,
            "remaining_gates":["native_d1_import_cost","remote_index_and_sequence_compatibility",
                              "catch_up_live_changes","validate_production_rowid_cursors","binding_switch_and_rollback"]}
    source.close();dest.close()
    return report


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--backup",required=True)
    parser.add_argument("--report",required=True)
    parser.add_argument("--emit-part",type=int)
    parser.add_argument("--emit-to")
    parser.add_argument("--expected-part-sha")
    args=parser.parse_args()
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw=Path(args.backup).read_bytes()
    assert raw[:4]==b"BIR1"
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp)
        parts=p/"parts";parts.mkdir()
        db=sqlite.connect(str(p/"source.sqlite"))
        db.executescript(dump.decode())
        db.close()
        del dump
        report=replay(p/"source.sqlite",p/"candidate.sqlite",parts)
        report["encrypted_backup_sha256"]=hashlib.sha256(raw).hexdigest()
        report["backup_run_id"]=os.environ.get("BACKUP_RUN_ID")
        Path(args.report).write_text(json.dumps(report,indent=2),encoding="utf-8")
        if args.emit_part is not None:
            assert args.emit_to and args.expected_part_sha, "Explicit part destination and verified digest required"
            part=next(x for x in report["parts"] if x["part"]==args.emit_part)
            payload=(parts/("part-%04d.sql"%args.emit_part)).read_bytes()
            assert hashlib.sha256(payload).hexdigest()==part["sha256"]==args.expected_part_sha
            with open(args.emit_to,"xb") as out: out.write(payload)
        print(json.dumps({k:v for k,v in report.items() if k not in ("parts","tables","source_pages","candidate_pages")},ensure_ascii=False))
        print("TABLE_SUMMARY",json.dumps([{k:v for k,v in x.items() if k!="snapshot_sha256"} for x in report["tables"]]))
        if report["candidate_pages"]["available"]:
            print("CANDIDATE_PAGES",json.dumps(report["candidate_pages"]["by_table"]))


if __name__=="__main__":
    main()
