"""Offline replay of a previously encrypted Radar backup; no Cloudflare access."""
import gzip
import hashlib
import json
import os
import pysqlite3 as sqlite3
import tempfile
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from radar.history_archive import archive_batch, restore_row, decode_history_rows
from radar.raw_payload import read_archive_records

ARCHIVE = "bir-raw-history-01"
ASSET = "radar-20261227T092833Z-52088180073-23e4a95c4da8c486.enc"


def run():
    encrypted = Path(ASSET).read_bytes()
    assert encrypted[:4] == b"RDR1"
    assert hashlib.sha256(encrypted).hexdigest().startswith("23e4a95c4da8c486")
    key = hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(), salt=encrypted[4:20],
                         n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump = gzip.decompress(AESGCM(key).decrypt(encrypted[20:32],encrypted[32:],b"radar-backup-v1"))
    del encrypted
    with tempfile.TemporaryDirectory() as tmp:
        source=sqlite3.connect(str(Path(tmp,"radar.sqlite")))
        source.row_factory=sqlite3.Row
        source.executescript(dump.decode("utf-8"))
        del dump
        assert source.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        source.commit()
        archive=sqlite3.connect(str(Path(tmp,"archive.sqlite")))
        archive.row_factory=sqlite3.Row
        archive.execute("CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL) WITHOUT ROWID")
        def query(sql, params):
            return [dict(r) for r in archive.execute(sql,params)]
        def batches(stmts):
            with archive:
                for s in stmts:
                    archive.execute(s["sql"],s["params"])
            return []
        def cas(table, rid, old, new):
            with source:
                return source.execute(f"UPDATE {table} SET raw_json=? WHERE id=? AND raw_json=?",(new,rid,old)).rowcount==1
        def reader(h,a):
            assert a==ARCHIVE
            return read_archive_records(query,[h])[0]["payload"]
        def backup(entries):
            # Independently read a local compressed copy; not a production backup.
            path=Path(tmp,"packet.gz")
            path.write_bytes(gzip.compress(json.dumps(entries,ensure_ascii=False).encode()))
            return json.loads(gzip.decompress(path.read_bytes()))
        report={}
        for table in ("kufar_versions","bir_versions"):
            originals=[dict(r) for r in source.execute(f"SELECT * FROM {table} WHERE raw_json IS NOT NULL ORDER BY id DESC LIMIT 100")]
            rows=originals
            before=Path(tmp,"radar.sqlite").stat().st_size
            totals={"archived":0,"bytes_saved":0,"conflicts":0}
            for start in range(0,len(rows),10):
                out=archive_batch(table,rows[start:start+10],ARCHIVE,query,batches,backup,cas)
                for k,v in out.items():totals[k]+=v
            ids=[r["id"] for r in rows]; marks=",".join("?" for _ in ids)
            after=[dict(r) for r in source.execute(f"SELECT * FROM {table} WHERE id IN ({marks}) ORDER BY id DESC",ids)]
            import copy
            decoded_before=decode_history_rows(copy.deepcopy(originals),lambda a,h:read_archive_records(query,h))
            decoded_after=decode_history_rows(copy.deepcopy(after),lambda a,h:read_archive_records(query,h))
            assert decoded_before==decoded_after
            assert totals["archived"]>0 and totals["conflicts"]==0
            physical_after=Path(tmp,"radar.sqlite").stat().st_size
            for row in after:restore_row(table,row,reader,cas)
            restored=[dict(r) for r in source.execute(f"SELECT * FROM {table} WHERE id IN ({marks}) ORDER BY id DESC",ids)]
            assert restored==originals
            report[table]={**totals,"sample":len(rows),"physical_before":before,"physical_after":physical_after,"verified":True}
        assert source.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        assert archive.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        print(json.dumps({"backup_asset":ASSET,"results":report,"archive_bytes":Path(tmp,"archive.sqlite").stat().st_size,"cloudflare_queries":0,"production_writes":0},ensure_ascii=False))


if __name__=="__main__":
    run()
