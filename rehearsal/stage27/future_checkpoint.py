"""Future independent checkpoint packer; no Cloudflare token or API accepted.
Input must be a set of *already captured* databases from a coordinated cut.
The capture fence and Cloudflare import/replay are validated in stage 28/29,
not here. This code never changes production databases or schedules.
"""
import gzip, json, os, re, shutil, sqlite3, tempfile
from pathlib import Path
from .envelope import seal, recover, sha, canonical
from .verify import database_fingerprint, restore_sql, projection, original_json

REQUIRED={
 "bir":{"bir_objects","bir_events","bir_scans","bir_excluded"},
 "ads":{"kufar_ads_live","kufar_bridge_events","pending_proposals"},
 "bridge":{"kufar_match_proposals","kufar_profiles","kufar_import_scans","kufar_bridge_state","kufar_bridge_seen_state","kufar_profile_cycle_seen","kufar_employee_profile_map","kufar_reference_snapshot","kufar_price_alert_state","kufar_price_alert_queue","proposal_applied_versions"},
 "shared":{"service_state"}
}
def verify_archive(db):
    result={}
    for h,p,n,t in db.execute("SELECT sha256,payload,payload_bytes,created_at FROM raw_payloads ORDER BY sha256"):
        assert isinstance(t,str) and t and len(p.encode())==n and sha(p.encode())==h
        original_json(p)
        result[h]=p
    return result
def validate_database_set(paths,layout):
    if set(paths)-set(REQUIRED)!={r for r in paths if re.fullmatch(r"bir-raw-history-(0[1-9]|10)",r)}:
        raise ValueError("Unexpected database role")
    if not set(REQUIRED)<=set(paths):raise ValueError("Missing required split database")
    if not isinstance(layout,dict) or not layout.get("cut_id") or not layout.get("captured_at"):
        raise ValueError("Missing coordinated cut metadata")
    if set(layout.get("groups",{}))!=set(REQUIRED):raise ValueError("Missing routing layout")
    if not isinstance(layout.get("views"),dict) or len(layout["views"])!=5:raise ValueError("Missing analytics view definitions")
    reports={};archives={}
    for role,path in paths.items():
        with sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro",uri=True) as db:
            report=database_fingerprint(db);tables=set(report["tables"])
            if role in REQUIRED:
                assert REQUIRED[role]<=tables,role
                assert set(layout["groups"][role])==tables,role
            else:
                assert tables=={"raw_payloads"}
                archives[role]=verify_archive(db)
            reports[role]=report
    with sqlite3.connect(f"{Path(paths['ads']).resolve().as_uri()}?mode=ro",uri=True) as ads:
        for (raw,) in ads.execute("SELECT raw_json FROM kufar_ads_live"):
            obj=json.loads(raw)
            if "_radar_raw_ref" not in obj:
                original_json(raw);continue
            ref=obj["_radar_raw_ref"]
            assert ref["v"]==1 and projection(original_json(archives[ref["archive"]][ref["sha256"]]))==projection(obj)
        # Pending work may be nonempty; it is included, not drained or deleted.
        pending=ads.execute("SELECT COUNT(*) FROM pending_proposals").fetchone()[0]
    with sqlite3.connect(f"{Path(paths['bridge']).resolve().as_uri()}?mode=ro",uri=True) as bridge:
        applied=bridge.execute("SELECT COUNT(*) FROM proposal_applied_versions").fetchone()[0]
    return reports,{"pending_proposals":pending,"applied_versions":applied}
def write_set(paths,layout,recipients,destination):
    # Freeze already captured local files before validating and sealing them.
    # The coordinated cross-DB cut is a precondition, not implied by copying.
    with tempfile.TemporaryDirectory(prefix='checkpoint-stage-') as tmp:
        stable={}
        for role,source in paths.items():
            if role not in REQUIRED and not re.fullmatch(r'bir-raw-history-(0[1-9]|10)',role):raise ValueError('Unexpected role')
            source=Path(source)
            for suffix in ('-wal','-journal'):
                side=Path(str(source)+suffix)
                if side.exists() and side.stat().st_size:raise ValueError('Input contains uncheckpointed journal')
            target=Path(tmp)/(role+'.sqlite')
            before=sha(source.read_bytes())
            shutil.copyfile(source,target)
            if sha(target.read_bytes())!=before or sha(source.read_bytes())!=before:raise ValueError('Input changed during capture')
            stable[role]=target
        return _write_set(stable,layout,recipients,destination)

def _write_set(paths,layout,recipients,destination):
    # All checks before creating any output. No partially published manifest.
    reports,state=validate_database_set(paths,layout)
    dest=Path(destination);dest.mkdir(parents=True,exist_ok=False)
    files=[]
    for role,path in sorted(paths.items()):
        raw=Path(path).read_bytes()
        meta={"kind":"checkpoint-sqlite","role":role,"format":"sqlite3-file-gzip","file_sha256":sha(raw),"fingerprint_sha256":sha(canonical(reports[role])),"rows":reports[role]["rows"],"table_count":len(reports[role]["tables"]),"cut_id":layout["cut_id"]}
        blob,head=seal(gzip.compress(raw,compresslevel=5),meta,recipients)
        name=role+".krb";(dest/name).write_bytes(blob)
        files.append({"name":name,"sha256":sha(blob),"bytes":len(blob),"metadata":{k:v for k,v in head.items() if k!="recipients"}})
    blob,head=seal(gzip.compress(canonical(layout)),{"kind":"checkpoint-layout","format":"json-gzip","cut_id":layout["cut_id"]},recipients)
    (dest/"layout.krb").write_bytes(blob);files.append({"name":"layout.krb","sha256":sha(blob),"bytes":len(blob),"metadata":{k:v for k,v in head.items() if k!="recipients"}})
    manifest={"version":2,"cut_id":layout["cut_id"],"captured_at":layout["captured_at"],"state":state,"files":files}
    (dest/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=True,indent=2)+"\n")
    return manifest
def read_set(source,private,destination):
    dest=Path(destination)
    if dest.exists():raise FileExistsError('Refuse to replace an existing recovery directory')
    dest.parent.mkdir(parents=True,exist_ok=True)
    # Expose no final restore path until all databases and archive references
    # have passed verification. Temporary partial plaintext is removed on error.
    with tempfile.TemporaryDirectory(prefix='restore-stage-',dir=dest.parent) as tmp:
        staged=Path(tmp)/'verified'
        result=_read_set(source,private,staged)
        staged.rename(dest)
        return result

def _read_set(source,private,destination):
    source=Path(source);dest=Path(destination)
    manifest=json.loads((source/"manifest.json").read_text())
    dest.mkdir(parents=True,exist_ok=False)
    paths={};layout=None;expected={}
    for item in manifest["files"]:
        name=item["name"]
        if not re.fullmatch(r"[a-z0-9-]+\.krb",name):raise ValueError("Invalid asset name")
        blob=(source/name).read_bytes()
        assert sha(blob)==item["sha256"] and len(blob)==item["bytes"]
        meta,compressed=recover(blob,private)
        assert meta["cut_id"]==manifest["cut_id"] and {k:v for k,v in meta.items() if k!="recipients"}==item["metadata"]
        raw=gzip.decompress(compressed)
        if meta["kind"]=="checkpoint-layout":
            assert layout is None;layout=json.loads(raw);continue
        assert meta["kind"]=="checkpoint-sqlite" and name==meta["role"]+".krb"
        assert sha(raw)==meta["file_sha256"]
        path=dest/(meta["role"]+".sqlite");path.write_bytes(raw)
        paths[meta["role"]]=path;expected[meta["role"]]=meta
    assert layout and layout["cut_id"]==manifest["cut_id"]
    reports,state=validate_database_set(paths,layout)
    assert state==manifest["state"]
    for role,report in reports.items():
        assert sha(canonical(report))==expected[role]["fingerprint_sha256"]
        assert report["rows"]==expected[role]["rows"] and len(report["tables"])==expected[role]["table_count"]
    return {"databases":len(paths),"rows":sum(r["rows"] for r in reports.values()),"state":state,"reports":reports}
