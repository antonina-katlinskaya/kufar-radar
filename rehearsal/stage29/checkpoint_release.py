"""Publish encrypted daily deltas only for a confirmed cut, then read back."""
import hashlib,json,os,re,subprocess,sys,tempfile
from pathlib import Path
from .runtime_entry import remote_runtime
from .sparse_checkpoint import load_anchor_manifest
from .prepare_inactive_roles import BINDINGS
from .writer_control import REPO

def require(ok):
    if not ok:raise RuntimeError("Unverified checkpoint or inactive cut")

def gh(*args):
    return subprocess.check_output(["gh","release",*args,"-R",REPO],text=True)

def verify(folder,cfg,digest):
    manifest=json.loads((folder/"manifest.json").read_bytes())
    require(manifest["version"]==1 and manifest["type"]=="sparse-delta" and
            manifest["anchor_sha256"]==digest and all(manifest[k]==cfg[k] for k in ("cut_id","epoch","schema_digest")))
    names={r+".krb" for r in ("bir","ads","bridge","shared","layout")}
    require(len(manifest["files"])==5 and {v["name"] for v in manifest["files"]}==names)
    for v in manifest["files"]:
        data=(folder/v["name"]).read_bytes()
        require(len(data)==v["bytes"] and hashlib.sha256(data).hexdigest()==v["sha256"])

def run(mode,root,*,trial=False):
    require(mode in ("publish","audit") and os.environ["GITHUB_REPOSITORY"]==REPO
            and os.environ["GITHUB_REF"]=="refs/heads/main")
    path=os.environ["STAGE29_RUNTIME_CONFIG"]
    cfg=json.loads(Path(path).read_text())
    require(cfg["bindings"]==BINDINGS)
    rt=remote_runtime(path)
    def receipt():
        row,=rt.clients["shared"].query("SELECT owner,anchor,phase,cut_id FROM stage29_session WHERE id=1")
        require(row["phase"]==("trial" if trial else "confirmed") and row["cut_id"]==cfg["cut_id"]
                and re.fullmatch("[0-9]+-[0-9]+",row["owner"]) and re.fullmatch("[a-f0-9]{64}",row["anchor"]))
        return row
    row=receipt()
    digest=row["anchor"]
    anchor=root/"anchor"
    gh("download","bir-stage29-anchor-"+row["owner"],"-D",str(anchor))
    require(load_anchor_manifest(anchor,digest)[0]["config"]==cfg)
    prefix="bir-stage29-daily-"+row["owner"]+"-"
    local=root/"encrypted"
    if mode=="publish":
        subprocess.run([sys.executable,"-m","rehearsal.stage29.daily_checkpoint",path,str(anchor),digest,str(local)],
                       env=dict(os.environ,STAGE29_CHECKPOINT_ENABLED="1"),check=True)
        verify(local,cfg,digest)
        tag=prefix+os.environ["GITHUB_RUN_ID"]+"-"+os.environ["GITHUB_RUN_ATTEMPT"]
        require(receipt()==row)
        gh("create",tag,"--target",os.environ["GITHUB_SHA"],"--draft","--latest=false","--title",tag,
           "--notes","Anchor SHA256 "+digest,*map(str,local.iterdir()))
    else:
        origin=os.getenv("UPSTREAM_RUN","")
        require(not origin or origin.isdigit())
        tags=json.loads(gh("list","--limit","100","--exclude-drafts","--json","tagName,createdAt"))
        valid=[r for r in tags if re.fullmatch(prefix+(origin or "[0-9]+")+"-[0-9]+",r["tagName"])]
        require(valid)
        tag=max(valid,key=lambda r:r["createdAt"])["tagName"]
    copy=root/"readback"
    gh("download",tag,"-D",str(copy))
    verify(copy,cfg,digest)
    if mode=="publish":
        require(all((copy/p.name).read_bytes()==p.read_bytes() for p in local.iterdir()))
        require(receipt()==row)
        gh("edit",tag,"--draft=false","--latest=false")
    print("Verified encrypted checkpoint",tag)

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as folder:run(sys.argv[1],Path(folder))
