"""Materialize explicit enabled workflow config; no D1 operation."""
import json,os,sys
from pathlib import Path
from rehearsal.stage29.runtime_entry import validate_config
def main():
    if os.getenv("STAGE29_RUNTIME_ENABLED")!="1" or os.getenv("GITHUB_REF")!="refs/heads/main":
        raise RuntimeError("Stage 29 workflow not activated")
    cfg=validate_config(json.loads(os.environ["STAGE29_CONFIG_JSON"]))
    path=Path(os.environ["RUNNER_TEMP"])/"stage29-runtime.json"
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w") as f:json.dump(cfg,f)
    with open(os.environ["GITHUB_ENV"],"a") as f:f.write("STAGE29_RUNTIME_CONFIG="+str(path)+"\n")
if __name__=="__main__":main()
