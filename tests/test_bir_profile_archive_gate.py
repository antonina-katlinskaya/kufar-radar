import json
import bir_profile_archive_gate as gate

def test_gate_requires_all_expected_verified_archive_rows(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CF_ACCOUNT_ID",gate.b.ACCOUNT)
    monkeypatch.setattr(gate.b,"api",lambda:{"uuid":gate.b.TARGET,"name":gate.b.TARGET_NAME,"file_size":87_003_136})
    monkeypatch.setattr(gate.b,"quota",lambda:True)
    def query(sql):
        if "bir_compact_bucket_progress" in sql:
            return {"results":[{"buckets":4096,"archived_rows":236398,"blocks":8192,"verified":4096}]}
        if "compact_profile_buckets" in sql:
            return {"results":[{"n":8192}]}
        if "compact_profile_lookup" in sql:
            return {"results":[{"n":4224}]}
        if "compact_profile_blocks" in sql:
            return {"results":[{"n":33}]}
        raise AssertionError(sql)
    monkeypatch.setattr(gate.b,"query",query)
    gate.main()
    result=json.loads((tmp_path/"profile-archive-gate.json").read_text())
    assert result["status"]=="profile_archive_ready"
    assert result["production_writes"]==0

def test_gate_stops_before_queries_when_quota_reserve_is_not_available(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CF_ACCOUNT_ID",gate.b.ACCOUNT)
    monkeypatch.setattr(gate.b,"api",lambda:{"uuid":gate.b.TARGET,"name":gate.b.TARGET_NAME,"file_size":87_003_136})
    monkeypatch.setattr(gate.b,"quota",lambda:False)
    monkeypatch.setattr(gate.b,"query",lambda sql: (_ for _ in ()).throw(AssertionError("unexpected D1 query")))
    gate.main()
    result=json.loads((tmp_path/"profile-archive-gate.json").read_text())
    assert result["status"]=="quota_stop_before_archive_gate"
    assert result["production_writes"]==0
