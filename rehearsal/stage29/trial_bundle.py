"""Build the same bounded trial manifest for the GitHub and native entrypoints."""
import json
from pathlib import Path
from . import trial_meter
from .runtime_entry import validate_config, schema_metadata
from .prepare_inactive_roles import BINDINGS
from rehearsal.stage28.overlay_runtime import APPEND


def native_entry(cfg,meta,plans):
    validate_config(cfg)
    if not cfg["cut_id"].startswith("trial-") or cfg["bindings"]!=BINDINGS:
        raise RuntimeError("Unpinned trial target")
    if trial_meter.for_cut(meta,cfg)!=plans:raise RuntimeError("Native limits do not match cut")
    # Preserve the exact field order of finalize_inactive_roles' deployment
    # config, including the physical binding inventory. The encrypted anchor
    # uses sorted canonical JSON; loading it must reconstruct the same native
    # module bytes as the original admission, not an alternate version.
    cfg={k:cfg[k] for k in ("version","cut_id","epoch","schema_digest","bindings")}
    cfg["bindings"]={r:{k:cfg["bindings"][r][k] for k in ("id","name")} for r in BINDINGS}
    schema={r:[s for s,_ in stmts if s.startswith("CREATE ")] for r,stmts in plans.items()}
    compact={t:{k:m[k] for k in ("role","cols","pk","seq","base","triggers")} for t,m in meta.items()}
    src=Path(__file__).with_name("deployment_entry.mjs").read_text()
    for var,data in (("STAGE29_NATIVE_CONFIG",dict(cfg,trialSchema=schema)),("STAGE29_NATIVE_META",compact)):
        token="env."+var
        if src.count(token)!=2:raise RuntimeError("Changed entry contract")
        src=src.replace(token,var)
        src="const "+var+"="+json.dumps(json.dumps(data,separators=(",",":")))+";\n"+src
    return src


def validate_trial(clients,cfg,meta,plans):
    if cfg["bindings"]!=BINDINGS or not cfg["cut_id"].startswith("trial-"):
        raise RuntimeError("Wrong trial")
    for role,stmts in plans.items():
        db=clients[role]
        counter=trial_meter.readback(db,stmts)
        if len(counter)!=1 or min(counter[0].values())<0:raise RuntimeError("Invalid trial counters")
        if db.query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")!=[dict(role=role,cut_id=cfg["cut_id"],schema_digest=cfg["schema_digest"])]:
            raise RuntimeError("Trial identity differs")


def prepare_trial(clients,cfg,usage,check_exclusive):
    validate_config(cfg)
    if cfg["bindings"]!=BINDINGS or not cfg["cut_id"].startswith("trial-"):
        raise RuntimeError("Unexpected trial")
    base=clients["baseline"]
    meta,digest=schema_metadata(base)
    if digest!=cfg["schema_digest"]:raise RuntimeError("Trial baseline changed")
    size=base._req("",None)["file_size"]
    plans=trial_meter.install(clients,cfg,meta,size,usage,check_exclusive)
    validate_trial(clients,cfg,meta,plans)
    return native_entry(cfg,meta,plans),plans


def preview():
    import os,sqlite3,contextlib
    from .daily_checkpoint import account_usage
    from .trial_capacity import trial_window
    from .prepare_inactive_roles import SCHEMA
    from rehearsal.stage28.d1_overlay_transport import D1Rest
    account=os.environ["CF_ACCOUNT_ID"]
    usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    clients={role:D1Rest(account,os.environ["CF_D1_API_TOKEN"],item["id"],readonly=True,
              expected_name=item["name"],allowed_ids={item["id"]}) for role,item in BINDINGS.items()}
    base=clients["baseline"]
    size=base._req("",None)["file_size"]
    window=trial_window(size,usage)
    meta,digest=schema_metadata(base)
    plans=trial_meter.plan(meta,size,usage)
    cfg=dict(version=1,cut_id=f"trial-{window['trial_serialized_bytes_limit']}-preview",epoch=1,schema_digest=digest,bindings=BINDINGS)
    source=native_entry(cfg,meta,plans)
    out=Path(os.environ["RUNNER_TEMP"])/"meter-preview"
    out.mkdir()
    for role,stmts in plans.items():
        schema=clients[role].query(SCHEMA)
        with contextlib.closing(sqlite3.connect(out/(role+".sqlite"))) as db:
            for kind in ("table","index","trigger"):
                for r in schema:
                    if r["type"]==kind and r["sql"]: db.execute(r["sql"])
            for t,cols in trial_meter.inventory(meta,role,APPEND).items():
                actual=[r[1] for r in db.execute("PRAGMA table_info("+trial_meter.ident(t)+")")]
                if actual!=list(cols):raise RuntimeError("Trial columns differ "+t)
            for sql,args in stmts:db.execute(sql,args)
            db.execute("INSERT INTO overlay_identity(id,role,cut_id,schema_digest) VALUES(1,?,?,?)",(role,cfg["cut_id"],digest))
            db.commit()
    (out/"entry.mjs").write_text(source+"\nexport {STAGE29_NATIVE_CONFIG,STAGE29_NATIVE_META};\n")
    print("METER_PREVIEW",size,usage,window["trial_serialized_bytes_limit"],len(source),{r:len(v)-2 for r,v in plans.items()},flush=True)


if __name__=="__main__":
    preview()
