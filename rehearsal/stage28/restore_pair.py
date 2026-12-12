"""Restore only two exact legacy release assets to isolated files."""
import os, sys, json, hashlib
from pathlib import Path
import pysqlite3 as sqlite
from rehearsal.stage27.envelope import legacy_decrypt,sha
from rehearsal.stage27.verify import restore_sql
ROOT=Path(sys.argv[1])
OUT=Path(sys.argv[2])
TOKEN=os.environ.pop("CF_D1_API_TOKEN")
expected=[
("a","bir-20261211T145439Z-48807499998-ea2b2d1123ecaac9.enc","ea2b2d1123ecaac91a5b5707fac17286de82f6c0d0c0bf5f9d68e1311747e067",587070),
("b","bir-20261212T010808Z-48910740964-490a003cc9112ec8.enc","490a003cc9112ec802fc91d81964226e098bfa9d8613cbfc1c27866a1c8aa409",590309)]
for label,name,digest,count in expected:
    blob=(ROOT/name).read_bytes()
    assert sha(blob)==digest
    kind,payload=legacy_decrypt(blob,TOKEN)
    assert kind=="history-sql"
    d=restore_sql(payload,OUT/(label+".sqlite"),sqlite)
    assert d.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    names=[r[0] for r in d.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    assert len(names)==17
    total=sum(d.execute('SELECT COUNT(*) FROM "'+t.replace('"','""')+'"').fetchone()[0] for t in names)
    assert total==count
    d.close()
    print("STAGE28_BACKUP",label,total,digest,flush=True)
