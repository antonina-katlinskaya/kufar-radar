import sqlite3
import pytest
from radar.history_archive_safety import admit, portable_backup_rows, require_self_contained
from radar.history_archive import pointer
from test_history_archive_candidate import CandidateTest, ARCHIVE

def test_free_quota_admission():
    t=dict(fresh=True,reads=2000000,writes=20000,reserved_reads=1000000,reserved_writes=30000)
    assert admit(t)
    for change in (dict(fresh=False),dict(reads=3990000),dict(writes=69000),dict(reads=None),dict(writes=-1)):
        assert not admit(dict(t,**change))
    assert not admit(t,12001,0)
    assert not admit(t,0,1201)
    assert not admit(None)

def test_interrupted_source_and_retry():
    c=CandidateTest()
    c.setUp()
    try:
        def interrupted(*args):
            raise RuntimeError('interrupted')
        with pytest.raises(RuntimeError):
            c.offload(cas=interrupted)
        assert c.rows('kufar_versions')[0]['raw_json']==c.old
        assert c.offload()['archived']==1
        assert c.offload()['archived']==0
        assert c.query('SELECT COUNT(*) n FROM raw_payload_lookup',[])[0]['n']==1
        with pytest.raises(ValueError):
            require_self_contained(c.db)
        restored=portable_backup_rows('kufar_versions',c.rows('kufar_versions'),c.reader)
        assert restored[0]['raw_json']==c.old
        c.db.execute('UPDATE kufar_versions SET raw_json=?',(restored[0]['raw_json'],))
        require_self_contained(c.db)
    finally:
        c.db.close()
