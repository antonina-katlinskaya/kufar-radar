"""Build three disabled native Worker deployment manifests from sealed data.
No deployment, secrets, database writes or schedule changes are performed.
"""
import contextlib,json,os,re
from pathlib import Path
from rehearsal.stage29.runtime_entry import validate_config,schema_metadata,ORIGINAL
from rehearsal.stage29.baseline_freeze import verify
from rehearsal.stage28.overlay_runtime import LocalDB
from rehearsal.stage29.sparse_checkpoint import open_db
ROLES={"baseline":"BASELINE","bir":"BIR_DELTA","ads":"ADS_DELTA","bridge":"BRIDGE_DELTA","shared":"SHARED_DELTA"}
def build(config_path,baseline,destination):
    cfg=validate_config(json.loads(Path(config_path).read_text()))
    root=Path(destination).resolve()
    if root.exists():raise FileExistsError(root)
    with contextlib.closing(open_db(baseline)) as c:
        db=LocalDB(c);rows=verify(db,ORIGINAL)
        if len(rows)!=1 or rows[0]["cut_id"]!=cfg["cut_id"]:raise RuntimeError("Wrong baseline seal")
        meta,fingerprint=schema_metadata(db)
        if fingerprint!=cfg["schema_digest"]:raise RuntimeError("Wrong baseline metadata")
    # Restrict native metadata to the actual SQL surface of the two source
    # collectors. Other historical tables (including composite-PK tables)
    # remain in physical storage and are handled by the Python consumers.
    source_dir=Path(__file__).resolve().parents[1]/"stage24"
    native_tables=set()
    for name in ("bir.mjs","bridge.mjs"):
        text=(source_dir/name).read_text()
        native_tables.update(re.findall(r"\b(?:FROM|JOIN|INTO|UPDATE|ON)\s+((?:bir_|kufar_|pending_proposals|proposal_applied_versions|service_state)\w*)",text,re.I))
    if not native_tables or not native_tables<=set(meta):raise RuntimeError("Unknown native SQL table")
    compact={t:{k:m[k] for k in ("role","cols","pk","base","seq","triggers")} for t,m in meta.items() if t in native_tables}
    if any(len(m["pk"])!=1 for m in compact.values()):raise RuntimeError("Native collector uses an unsupported composite key")
    root.mkdir(parents=True)
    (root/"manifest.mjs").write_text("export const config="+json.dumps(cfg,ensure_ascii=True,separators=(",",":"))+";\nexport const meta="+json.dumps(compact,ensure_ascii=True,separators=(",",":"))+";\n")
    src=Path(__file__).with_name("native_schedule.mjs").resolve()
    rel=os.path.relpath(src,root).replace(os.sep,"/")
    if not rel.startswith("."):rel="./"+rel
    names={"bir":"bir-overlay-native-bir","bridge":"bir-overlay-native-bridge","child":"bir-overlay-native-child"}
    for kind,name in names.items():
        call="child(config,meta)" if kind=="child" else f"parent({json.dumps(kind)},config,meta)"
        (root/(kind+".mjs")).write_text(f"import {{parent,child}} from {json.dumps(rel)};\nimport {{config,meta}} from './manifest.mjs';\nexport default {call};\n")
        lines=[f"name = {json.dumps(name)}",f"main = {json.dumps(kind+'.mjs')}",'compatibility_date = "2026-12-01"',"workers_dev = false","preview_urls = false","","[vars]",'STAGE29_NATIVE_ENABLED = "0"']
        for role,binding in ROLES.items():
            entry=cfg["bindings"][role]
            lines.extend(["","[[d1_databases]]",f"binding = {json.dumps(binding)}",f"database_name = {json.dumps(entry['name'])}",f"database_id = {json.dumps(entry['id'])}"])
        if kind!="child":lines.extend(["","[[services]]",'binding = "NATIVE_CHILD"',f"service = {json.dumps(names['child'])}"])
        # Deliberately omit [triggers]. The existing production crons remain
        # on the old workers until the final coordinated cutover.
        (root/("wrangler-"+kind+".toml")).write_text("\n".join(lines)+"\n")
    (root/"required-native-guards.json").write_text(json.dumps({role:[ddl for t,m in meta.items() if m["role"]==role for ddl in m["triggers"]] for role in ("bir","ads","bridge","shared")},ensure_ascii=False,indent=2))
    return {"workers":3,"bound_roles":5,"native_tables":len(compact),"default_disabled":True,"schedules_created":0,"production_writes":0}
if __name__=="__main__":
    import sys
    print(json.dumps(build(*sys.argv[1:4]),sort_keys=True))
