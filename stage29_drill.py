import os,sys,json
from rehearsal.stage29 import cutover_run as c, d1_cutover_gate as gate
from rehearsal.stage29.trial_session import DDL,Session
w=c.writers
w.JOBS=['stage29-dummy.yml']
w.OLD,w.NEW,w.WORKERS={},{},[]
c.ready=lambda mode,cfg,snap:mode=='legacy' and snap=={'stage29-dummy.yml':'active'}
dbs={}
for role,(uid,name) in {"shared":["060fed41-8fba-4bc0-a19d-ef2fef145bb7","s29-interrupt-073bd5-shared"],"baseline":["6acdd246-4cfa-4320-a670-ce73f2ae83f0","s29-interrupt-073bd5-baseline"]}.items():
    assert name.startswith('s29-interrupt-073bd5-') and uid not in {v['id'] for v in c.BINDINGS.values()}
    dbs[role]=c.D1Rest(os.environ['CF_ACCOUNT_ID'],os.environ['CF_D1_API_TOKEN'],uid,readonly=False,expected_name=name,allowed_ids={uid})
db,b=dbs['shared'],dbs['baseline']
owner=os.environ['GITHUB_RUN_ID']+'-1'
cut='trial-1050000-'+owner
s=Session(db,cut,owner)
if sys.argv[1]=='stop':
    import time
    c.rescue_preparation(dbs,'49239078195-1')
    assert w.states()=={'stage29-dummy.yml':'active'}
    db.batch([('DROP TABLE '+n,[]) for n in ['stage29_session','cutover_owners','cutover_control']])
    b.batch([('DROP TABLE '+c.seal.qi(n),[]) for n in sorted(c.ORIGINAL)])
    orig=w.request
    def diagnostic(url,*a,**kw):
        data=orig(url,*a,**kw)
        if 'workflow_runs' in data:print(url.split('status=')[-1],data['total_count'],len(data['workflow_runs']),[x.get('path') for x in data['workflow_runs']][:4])
        return data
    w.request=diagnostic
    s.gate.initialize()
    s.gate.close(0)
    b.batch([('CREATE TABLE '+c.seal.qi(n)+'(id INTEGER PRIMARY KEY)',[]) for n in sorted(c.ORIGINAL)])
    b.execute('INSERT INTO '+c.seal.qi(sorted(c.ORIGINAL)[0])+' VALUES(42)',[])
    snapshot=w.states()
    assert c.ready('legacy',None,snapshot)
    db.batch([(DDL,[]),("INSERT INTO stage29_session VALUES(1,?,?,'parking',?,'','')",[cut,owner,json.dumps(snapshot)])])
    for _ in range(5):
        if s.park_legacy():break
        time.sleep(5)
    assert s.holds('parked')
    s.move('parked','sealing')
    c.seal.install(b,c.ORIGINAL,seal=(cut,'drill'))
    s.move('sealing','sealed')
    print('SEALED_WITHOUT_OUTPUT',flush=True)
    os._exit(73)
was_sealed=s.holds('sealed')
c.connections=lambda:dbs
sys.argv=['cutover_run','rescue']
c.main()
assert s.holds('restored') and w.states()==s.snapshot()
assert c.seal.user_tables(b)==set(c.ORIGINAL)
assert b.query('SELECT id FROM '+c.seal.qi(sorted(c.ORIGINAL)[0]))==[{'id':42}]
print('RESTORED_WITHOUT_CONFIG')
assert was_sealed
