import copy
import json
from types import SimpleNamespace
from unittest.mock import patch
from radar.history_archive import pointer, decode_history_rows, digest
from radar.radar_raw_storage import pack_text
from radar.audit import listing_replaced
from radar.main import backdated_change_lines, telegram_html
from test_audit_policy import bir, kufar, session, trust

def test_archive_business_parity():
    archive = 'bir-raw-history-01'
    for area, price, native, expected_replaced in [(36.2,51000,55000,True),(31.1,45000,49000,False),(31.1,47000,50000,False),(31.1,46000,50000,False)]:
        rows=[]
        for i,a,p,n,img in [(2,area,price,native,'new'),(1,31.1,47000,50000,'old')]:
            raw=json.dumps({'primary_image_id':img,'currency':'USD','calculator':[{'currency':'USD','price':n*100}],'padding':'x'*2000})
            rows.append(dict(id=i,observed_at=f'2026-09-24T0{6+i}:00:00+00:00',area=a,rooms=1,floor=8,title=img,address='Минск',price_eur=p,raw_json=pack_text(raw)))
        originals={digest(r['raw_json']):r['raw_json'] for r in rows}
        archived=[dict(r,raw_json=pointer(r['raw_json'],archive)) for r in rows]
        def loader(a, hashes):
            assert a==archive
            return [{'sha256':h,'payload':originals[h]} for h in hashes]
        listing=kufar(price_eur=price,area=area,raw={'list_time':'2026-09-20T00:00:00+00:00'})
        def evaluate(stored):
            decoded=decode_history_rows(copy.deepcopy(stored),loader)
            item=trust(session([bir()]))
            item.recent_versions['ad-1']=decoded
            item.passport_updated_at['ad-1']='2026-09-24T07:00:00+00:00'
            with patch('radar.audit.now',return_value='2026-09-24T09:00:00+00:00'):
                result=item.audit(listing)
                events=item.sync(listing,result)
            db=SimpleNamespace(query=lambda *args: decoded)
            lines=backdated_change_lines(db,{'occurred_at':'2026-09-24T09:00:00+00:00'},listing)
            return listing_replaced(decoded),result,events,item.statements,lines,telegram_html('\n'.join(lines))
        before=evaluate(rows)
        after=evaluate(archived)
        assert before==after
        assert before[0]==expected_replaced
        if native==50000 and area==31.1:
            assert not before[4]
        else:
            assert before[4]
