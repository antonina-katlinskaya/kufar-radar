import copy
import json
from types import SimpleNamespace
from radar.history_archive import pointer, digest, decode_history_rows
from radar.main import fmt_event_group, telegram_html, event_link_keyboard
from test_audit_policy import kufar

def test_full_telegram_card_archive_parity():
    archive='bir-raw-history-01'
    rows=[dict(observed_at=f'2026-09-24T0{i}:00:00+00:00',price_eur=p,area=31.1,rooms=1,floor=8,address='Минск',raw_json=json.dumps({'currency':'EUR','calculator':[{'currency':'EUR','price':p*100}]})) for i,p in [(8,45000),(7,47000)]]
    originals={digest(r['raw_json']):r['raw_json'] for r in rows}
    archived=[dict(r,raw_json=pointer(r['raw_json'],archive)) for r in rows]
    def loader(a,hashes):
        assert a==archive
        return [{'sha256':h,'payload':originals[h]} for h in hashes]
    k=kufar(price_eur=45000,raw={'list_time':'2026-09-20T00:00:00+00:00'})
    for kind in ('NEW_MISMATCH','PROBABLE_MISMATCH'):
        event=dict(event_type=kind,field_name='price',object_key=None,occurred_at='2026-09-24T09:00:00+00:00',old_value='47000',new_value='45000',bir_value='{"fast":47000,"regular":50000}')
        def render(stored):
            db=SimpleNamespace(query=lambda *args:decode_history_rows(copy.deepcopy(stored),loader),get_state=lambda key:'2026-09-24T08:00:00+00:00')
            return telegram_html(fmt_event_group(db,[event],k)),event_link_keyboard(db,event,k)
        before=render(rows)
        assert before==render(archived)
        assert '47 000' in before[0] and '45 000' in before[0]
        assert 'ЗАДНИМ ЧИСЛОМ' in before[0]
