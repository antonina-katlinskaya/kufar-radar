"""One isolated real D1 pilot; never touches production tables or databases."""
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from radar.history_archive import archive_batch, digest, restore_row
from radar.history_archive_safety import portable_backup_rows, READ_BUDGET, WRITE_BUDGET
from radar.raw_payload import read_archive_records

sys.path.insert(0, str(Path('.github/scripts').resolve()))
import bir_compact_copy_bootstrap as cf

TARGET = '3952ede0-31cb-4e25-a78e-3664e39f2a95'
NAME = 'bir-packed-cost-pilot-20261221'
ARCHIVE = 'bir-raw-history-01'  # logical pointer label only; never resolved against production
TABLES = ('kufar_versions','bir_versions','raw_payloads','raw_payload_blocks','raw_payload_lookup')

def main():
    if os.environ.get('GITHUB_REF') != 'refs/heads/experiment/radar-history-archive-20261227':
        raise RuntimeError('Test branch only')
    os.environ.pop('COMPACT_PAID_WINDOW', None)
    cf.READ_BUDGET, cf.WRITE_BUDGET = READ_BUDGET, WRITE_BUDGET
    if not cf.quota():
        print('PILOT_BLOCKED: free quota guard', flush=True)
        return
    base = cf.ROOT+'/accounts/'+cf.ACCOUNT+'/d1/database/'+TARGET
    token = os.environ['CF_D1_API_TOKEN']
    def api(suffix='', body=None):
        out = cf.request(base+suffix, token, body)
        if not out.get('success'):
            raise RuntimeError('Pilot D1 rejected')
        return out['result']
    def size():
        item=api()
        if item['uuid'] != TARGET or item['name'] != NAME or not 0 <= int(item['file_size']) < 10_000_000:
            raise RuntimeError('Pilot target mismatch or too large')
        return int(item['file_size'])
    before=size()
    prefix='rh27_'+os.environ['GITHUB_RUN_ID']+'_'+os.environ['GITHUB_RUN_ATTEMPT']+'_'
    if not re.fullmatch(r'rh27_\d+_\d+_',prefix):
        raise RuntimeError('Invalid pilot prefix')
    counts={'reads':0,'writes':0,'requests':0}
    start=time.monotonic()
    def statements(items):
        if time.monotonic()-start>120 or counts['requests']>=100:
            raise RuntimeError('Pilot request cap')
        if len(items)>10 or counts['reads']+100*len(items)>READ_BUDGET or counts['writes']+10*len(items)>WRITE_BUDGET:
            raise RuntimeError('Pilot row cap')
        prepared=[]
        for item in items:
            sql=re.sub(r'\b('+'|'.join(TABLES)+r')\b',lambda m:prefix+m[0],item['sql'])
            prepared.append(dict(sql=sql,params=item['params']))
        counts['requests']+=1
        result=api('/query',{'batch':prepared} if len(prepared)>1 else prepared[0])
        if len(result)!=len(items) or not all(x['success'] for x in result):
            raise RuntimeError('Uncertain D1 response: stop, no blind retry')
        for x in result:
            for field,key in [('rows_read','reads'),('rows_written','writes')]:
                n=x['meta'][field]
                if type(n) is not int or n<0:
                    raise RuntimeError('Invalid D1 metering')
                counts[key]+=n
        if counts['reads']>READ_BUDGET or counts['writes']>WRITE_BUDGET:
            raise RuntimeError('Pilot budget exceeded')
        return result
    def query(sql, params=()):
        result=statements([dict(sql=sql,params=list(params))])[0]['results']
        if 'FROM sqlite_schema' in sql:
            return [dict(row,name=row['name'].removeprefix(prefix)) for row in result]
        return result
    def cas(table,rid,old,new):
        return statements([dict(sql=f'UPDATE {table} SET raw_json=? WHERE id=? AND raw_json=?',params=[new,rid,old])])[0]['meta']['changes']==1
    def rows(table):
        return query('SELECT id,raw_json FROM '+table+' ORDER BY id')
    # Unique deterministic synthetic rows, no private ads or production reads.
    originals=[dict(id=i,raw_json=json.dumps({'category':1050,'data':''.join(hashlib.sha256(f'{i}-{j}'.encode()).hexdigest() for j in range(48))})) for i in range(1,7)]
    query('CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL) WITHOUT ROWID')
    for table in TABLES[:2]:
        query(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY,raw_json TEXT NOT NULL)')
        statements([dict(sql=f'INSERT INTO {table} VALUES(?,?)',params=[x['id'],x['raw_json']]) for x in originals])
    seeded=size()
    setup=dict(counts)
    # Independent ciphertext on the runner; verify by reopening and decrypting.
    # This is intentionally a test backup, not a production release.
    key=AESGCM.generate_key(bit_length=256)
    folder=Path('pilot-evidence');folder.mkdir(exist_ok=True)
    backup_number=0
    def backup(entries):
        nonlocal backup_number
        backup_number+=1
        nonce=os.urandom(12)
        path=folder/f'batch-{backup_number}.enc'
        data=json.dumps(entries,ensure_ascii=False).encode()
        path.write_bytes(nonce+AESGCM(key).encrypt(nonce,data,b'radar-pilot'))
        raw=path.read_bytes()
        return json.loads(AESGCM(key).decrypt(raw[:12],raw[12:],b'radar-pilot'))
    def interrupted(*args):
        raise InterruptedError('Injected stop before source CAS')
    try:
        archive_batch(TABLES[0],rows(TABLES[0]),ARCHIVE,query,statements,backup,interrupted)
    except InterruptedError:
        pass
    else:
        raise AssertionError('Expected injected interruption')
    assert rows(TABLES[0])==originals
    cache={r['sha256']:r['payload'] for r in read_archive_records(query,[digest(x['raw_json']) for x in originals])}
    def reader(h,a):
        assert a==ARCHIVE
        return cache[h]
    results=[]
    for table in TABLES[:2]:
        result=archive_batch(table,rows(table),ARCHIVE,query,statements,backup,cas)
        assert result['archived']==len(originals) and result['conflicts']==0
        results.append(result)
        assert archive_batch(table,rows(table),ARCHIVE,query,statements,backup,cas)['archived']==0
        assert portable_backup_rows(table,rows(table),reader)==originals
    assert query('SELECT COUNT(*) n FROM raw_payload_lookup')[0]['n']==len(originals)
    archived=size()
    after_archive=dict(counts)
    packed=query('SELECT SUM(length(payload)) n FROM raw_payload_blocks')[0]['n']
    for table in TABLES[:2]:
        for row in rows(table):
            assert restore_row(table,row,reader,cas)
        assert rows(table)==originals
    report={'source_rows':12,'distinct_payloads':6,'logical_source_bytes_saved':sum(x['bytes_saved'] for x in results),'packed_payload_bytes':packed,'file_size_before':before,'file_size_seeded':seeded,'file_size_archived':archived,'file_size_restored':size(),'setup_cost':setup,'archive_and_verification_cost':{k:after_archive[k]-setup[k] for k in counts},'total_cost':counts,'interruption_retry':'pass','encrypted_backup_readback':'pass','exact_restore':'pass'}
    print('PILOT_RESULT '+json.dumps(report),flush=True)
    (folder/'report.json').write_text(json.dumps(report,indent=2))
    # Keep test rows for inspection, no DROP/DELETE. No new database.
if __name__=='__main__':
    main()
