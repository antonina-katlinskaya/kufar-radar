"""Export once after the existing Bir scan. One SELECT, no D1 writes or new source scan."""
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen
from datetime import datetime, timezone, timedelta
from realt_test.github_store import GitHubFile

from realt_test.shared_bir import (listing_from_history, snapshot_payload, can_reuse, timestamp)

SQL = """SELECT id,house,listing_json,detail_json,detail_fetched_at
FROM bir_objects WHERE present=1
AND EXISTS (SELECT 1 FROM
    (SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1)
    WHERE checked_at=?)"""

def payload(rows, checked_at):
    return snapshot_payload([listing_from_history(row) for row in rows], checked_at)

def main():
    meta=json.loads(Path(os.environ['BIR_EXPORT_META_PATH']).read_text())
    checked=meta['checked_at']
    # Stop before querying if the original scan was not successful/fresh.
    stamp=datetime.fromisoformat(checked.replace('Z','+00:00'))
    age=datetime.now(timezone.utc)-stamp
    if not meta.get('ok') or not timedelta(minutes=-5)<=age<=timedelta(minutes=35):
        raise RuntimeError('Original Bir scan is not fresh/successful')
    file=GitHubFile('realt-bir-snapshot','realt_state/bir.json')
    previous=file.read()
    if can_reuse(previous,checked):
        print(json.dumps({'export_skipped':'already exported','checked_at':checked}));return
    if previous.get('checked_at') and timestamp(previous['checked_at'])>timestamp(checked):
        raise RuntimeError('Newer export exists; refusing to replace it with an older scan')
    account=os.environ['CF_ACCOUNT_ID'];db=os.environ['BIR_D1_DATABASE_ID']
    req=Request(f'https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{db}/query',
                data=json.dumps({'sql':SQL,'params':[checked]}).encode(),method='POST',headers={
                'Authorization':'Bearer '+os.environ['CF_D1_API_TOKEN'],'Content-Type':'application/json'})
    with urlopen(req,timeout=60) as response:
        result=json.load(response)
    if not result.get('success') or len(result.get('result',[]))!=1 or not result['result'][0].get('success'):
        raise RuntimeError('Bir export query failed')
    block=result['result'][0]
    out=payload(block['results'],checked)
    file.write(out)
    print(json.dumps({'exported':len(out['items']),'checked_at':checked,
                      'd1_rows_read':block.get('meta',{}).get('rows_read'),
                      'd1_rows_written':block.get('meta',{}).get('rows_written')}))

if __name__=='__main__': main()
