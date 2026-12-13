"""Conservative trial admission and rollback-capacity policy.

This policy is a planning reserve, NOT a measured guarantee of D1 page
allocation or a reservation of shared-account quota. A trial may only start
with a separate verified rollback coordinator, independent backup and fence.
"""
from datetime import datetime,timezone
LIMIT=500_000_000
MIN_REMAINING=8_000_000
MAX_TRIAL_ROWS=500
MAX_TRIAL_BYTES=1_500_000
READ_RESERVE=500_000
WRITE_RESERVE=10_000
ROLLBACK_READ_ALLOWANCE=100_000
ROLLBACK_WRITE_ALLOWANCE=10_000
def check(size,usage,rows=MAX_TRIAL_ROWS,nbytes=MAX_TRIAL_BYTES,*,day=None):
    if type(size) is not int or not 0<size<LIMIT:raise RuntimeError("Unknown or exhausted source capacity")
    if type(rows) is not int or not 0<=rows<=MAX_TRIAL_ROWS or type(nbytes) is not int or not 0<=nbytes<=MAX_TRIAL_BYTES:raise RuntimeError("Trial delta exceeds conservative rollback bound")
    day=day or datetime.now(timezone.utc).date().isoformat()
    if set(usage)!={"date","read","write"} or usage["date"]!=day or any(type(usage[k]) is not int or usage[k]<0 for k in ("read","write")):raise RuntimeError("Missing or stale daily usage")
    # Allow for payload/index/page allocation beyond serialized bytes.
    # Observed 4.29 MB local growth for 10.56 MB historical delta is not a
    # Cloudflare guarantee. This estimate deliberately over-reserves.
    estimated=3*nbytes+8192*rows+1_000_000
    if LIMIT-size-estimated<MIN_REMAINING:raise RuntimeError("Insufficient conservative return-capacity reserve")
    if usage["read"]+ROLLBACK_READ_ALLOWANCE+READ_RESERVE>5_000_000:raise RuntimeError("Insufficient rollback read quota reserve")
    if usage["write"]+ROLLBACK_WRITE_ALLOWANCE+WRITE_RESERVE>100_000:raise RuntimeError("Insufficient rollback write quota reserve")
    return {"baseline_bytes":size,"trial_rows_limit":rows,"trial_serialized_bytes_limit":nbytes,
            "estimated_rollback_growth_bytes":estimated,"estimated_remaining_bytes":LIMIT-size-estimated,
            "read_allowance":ROLLBACK_READ_ALLOWANCE,"write_allowance":ROLLBACK_WRITE_ALLOWANCE,
            "physical_growth_guaranteed":False,"quota_reserved":False,"authorization_to_activate":False}
def before_seal(size,usage,*,day=None):
    # 20,480 bytes of schema growth on the actual schema copy; recheck
    # after seal on D1. Leave eight pages before selecting the cut ID.
    if type(size) is not int or size<=0:raise RuntimeError("Invalid pre-seal size")
    window=trial_window(size+32768,usage,day=day)
    from .trial_meter import check_peak
    check_peak(window["trial_serialized_bytes_limit"],17)
    return window


def trial_window(size,usage,*,day=None):
    # Preserve the row ceiling for broad profile changes. Round down in
    # 50 kB increments so that small file growth does not consume the floor.
    check(size,usage,0,0,day=day)
    available=LIMIT-size-MIN_REMAINING-1_000_000-8192*MAX_TRIAL_ROWS
    nbytes=min(MAX_TRIAL_BYTES,(available//150_000)*50_000)
    if nbytes<50_000:raise RuntimeError("No full-row trial window")
    return check(size,usage,MAX_TRIAL_ROWS,nbytes,day=day)

def main():
    import json,os
    from rehearsal.stage29.daily_checkpoint import account_usage
    from rehearsal.stage29.prepare_inactive_roles import BINDINGS
    from rehearsal.stage28.d1_overlay_transport import D1Rest
    if os.getenv("GITHUB_REPOSITORY")!="antonina-katlinskaya/kufar-radar" or os.getenv("STAGE29_TRIAL_PREFLIGHT")!="1":raise RuntimeError("Explicit read-only trial preflight required")
    account=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    b=BINDINGS["baseline"]
    db=D1Rest(account,token,b["id"],readonly=True,expected_name=b["name"],allowed_ids={b["id"]})
    size=db._req("",None)["file_size"]
    usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    result=before_seal(size,usage)
    result.update(usage=usage,production_writes=0)
    print("STAGE29_TRIAL_CAPACITY "+json.dumps(result,sort_keys=True),flush=True)
if __name__=="__main__":main()
