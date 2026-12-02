import json
from radar.models import KufarListing
from radar.store import kufar_change_relevant, price_change_relevant


def listing(**kwargs):
    values=dict(ad_id='1',url='x',profile_id='p',price_eur=30000,price_byn=100000,
                area=30.0,rooms=1,floor=2,address='Игоря Лученка, 22',title='Квартира',
                raw={'list_time':'2026-09-24T08:00:00Z'})
    values.update(kwargs)
    return KufarListing(**values)


def old_row(**kwargs):
    values=dict(active=1,price_eur=30000,price_byn=100000,area=30.0,rooms=1,floor=2,
                address='Игоря Лученка, 22',title='Квартира',
                raw_json='{"list_time":"2026-09-24T08:00:00Z"}')
    values.update(kwargs)
    return values


def test_euro_conversion_noise_is_not_a_real_listing_change_when_byn_is_stable():
    assert not price_change_relevant(old_row(),listing(price_eur=30100))
    assert not kufar_change_relevant(old_row(),listing(price_eur=30100))


def test_source_price_or_raise_time_change_is_audited():
    assert price_change_relevant(old_row(),listing(price_byn=100500))
    assert kufar_change_relevant(
        old_row(),listing(raw={'list_time':'2026-09-24T09:00:00Z'})
    )

def test_only_price_area_rooms_or_raise_trigger_audit():
    assert kufar_change_relevant(old_row(),listing(area=30.1))
    assert kufar_change_relevant(old_row(),listing(rooms=2))
    assert not kufar_change_relevant(old_row(),listing(floor=9))
    assert not kufar_change_relevant(old_row(),listing(address='Другой адрес'))
    assert not kufar_change_relevant(old_row(),listing(title='Другой заголовок'))


def test_paid_promotion_activation_triggers_audit():
    old=old_row(raw_json=json.dumps({
        'currency':'EUR',
        'calculator':[{'currency':'EUR','price':'3000000'}],
        'list_time':'2026-09-24T08:00:00Z',
        'paid_services':{'highlight':False,'polepos':False,'halva':False,'ribbons':None},
    }))
    new=listing(raw={
        'currency':'EUR',
        'calculator':[{'currency':'EUR','price':'3000000'}],
        'list_time':'2026-09-24T08:00:00Z',
        'paid_services':{'highlight':True,'polepos':False,'halva':False,'ribbons':None},
    })
    assert kufar_change_relevant(old,new)


def test_paid_promotion_removal_triggers_audit():
    old=old_row(raw_json=json.dumps({
        'currency':'EUR',
        'calculator':[{'currency':'EUR','price':'3000000'}],
        'list_time':'2026-09-24T08:00:00Z',
        'paid_services':{'highlight':True,'polepos':False},
    }))
    new=listing(raw={
        'currency':'EUR',
        'calculator':[{'currency':'EUR','price':'3000000'}],
        'list_time':'2026-09-24T08:00:00Z',
        'paid_services':{'highlight':False,'polepos':False},
    })
    assert kufar_change_relevant(old,new)


def test_missing_paid_services_equals_all_services_off():
    old=old_row(raw_json=json.dumps({
        'currency':'EUR',
        'calculator':[{'currency':'EUR','price':'3000000'}],
        'list_time':'2026-09-24T08:00:00Z',
    }))
    new=listing(raw={
        'currency':'EUR',
        'calculator':[{'currency':'EUR','price':'3000000'}],
        'list_time':'2026-09-24T08:00:00Z',
        'paid_services':{'highlight':False,'polepos':False,'halva':False,'ribbons':None},
    })
    assert not kufar_change_relevant(old,new)


def test_unknown_future_paid_service_also_triggers_audit():
    old=old_row(raw_json=json.dumps({
        'currency':'EUR',
        'calculator':[{'currency':'EUR','price':'3000000'}],
        'list_time':'2026-09-24T08:00:00Z',
        'paid_services':{},
    }))
    new=listing(raw={
        'currency':'EUR',
        'calculator':[{'currency':'EUR','price':'3000000'}],
        'list_time':'2026-09-24T08:00:00Z',
        'paid_services':{'x13':True},
    })
    assert kufar_change_relevant(old,new)


def test_exchange_rate_changes_are_ignored_when_original_currency_price_is_stable():
    raw={'currency':'USD','calculator':[{'currency':'USD','price':'3500000'}],
         'list_time':'2026-09-24T08:00:00Z'}
    old=old_row(price_byn=100000,raw_json='{"currency":"USD","calculator":[{"currency":"USD","price":"3500000"}],"list_time":"2026-09-24T08:00:00Z"}')
    assert not price_change_relevant(old,listing(price_eur=29900,price_byn=101000,raw=raw))
    changed_raw=dict(raw,calculator=[{'currency':'USD','price':'3600000'}])
    assert price_change_relevant(old,listing(raw=changed_raw))


class RecordingDB:
    def __init__(self, row):
        self.row = row
        self.writes = []

    def query(self, sql, params):
        return [self.row]

    def batch(self, statements):
        self.writes.extend(statements)


def test_save_kufar_does_not_write_when_only_exchange_rate_changes():
    from radar.store import save_kufar

    raw = {'currency': 'EUR', 'calculator': [{'currency': 'EUR', 'price': '3000000'}],
           'list_time': '2026-09-24T08:00:00Z'}
    db = RecordingDB(old_row(ad_id='1', fingerprint='old-fx-dependent',
                             raw_json=json.dumps(raw)))
    save_kufar(db, [listing(price_eur=30000, price_byn=101000, raw=raw)], 'p')
    assert db.writes == []


def test_reappeared_unchanged_ad_is_reactivated_without_audit():
    from radar.store import save_kufar

    raw = {'currency': 'EUR', 'calculator': [{'currency': 'EUR', 'price': '4248800'}],
           'list_time': '2026-07-09T05:51:27Z'}
    old = old_row(
        ad_id='1076366452', active=0, price_eur=42488, price_byn=143864.37,
        area=25.6, rooms=1, floor=5,
        raw_json=json.dumps(raw), fingerprint='old'
    )
    db = RecordingDB(old)
    changed = save_kufar(
        db,
        [listing(
            ad_id='1076366452', price_eur=42488, price_byn=143864.37,
            area=25.6, rooms=1, floor=5, raw=raw
        )],
        'p'
    )
    assert changed == []
    assert len(db.writes) == 1
    assert 'INSERT INTO kufar_ads' in db.writes[0][0]
    assert all('kufar_versions' not in sql for sql, _ in db.writes)


def test_reappeared_ad_with_real_price_change_is_audited():
    from radar.store import save_kufar

    old_raw = {'currency': 'EUR', 'calculator': [{'currency': 'EUR', 'price': '4248800'}],
               'list_time': '2026-07-09T05:51:27Z'}
    new_raw = {'currency': 'EUR', 'calculator': [{'currency': 'EUR', 'price': '4300000'}],
               'list_time': '2026-07-09T05:51:27Z'}
    old = old_row(
        ad_id='1076366452', active=0, price_eur=42488, price_byn=143864.37,
        area=25.6, rooms=1, floor=5,
        raw_json=json.dumps(old_raw), fingerprint='old'
    )
    db = RecordingDB(old)
    changed = save_kufar(
        db,
        [listing(
            ad_id='1076366452', price_eur=43000, price_byn=145000,
            area=25.6, rooms=1, floor=5, raw=new_raw
        )],
        'p'
    )
    assert [x.ad_id for x in changed] == ['1076366452']
    assert any('kufar_versions' in sql for sql, _ in db.writes)


def test_save_kufar_records_native_price_change():
    from radar.store import save_kufar

    raw = {'currency': 'EUR', 'calculator': [{'currency': 'EUR', 'price': '3000000'}],
           'list_time': '2026-09-24T08:00:00Z'}
    db = RecordingDB(old_row(ad_id='1', fingerprint='old-fx-dependent',
                             raw_json=json.dumps(raw)))
    changed = dict(raw, calculator=[{'currency': 'EUR', 'price': '3100000'}])
    save_kufar(db, [listing(price_eur=31000, price_byn=104000, raw=changed)], 'p')
    assert len(db.writes) == 2
    assert any('kufar_versions' in sql for sql, _ in db.writes)


def test_no_replay_of_recovered_kufar_listings_before_december_cutoff():
    from radar.store import _fresh_first_seen_listing
    checked = '2026-12-02T16:05:00Z'
    assert not _fresh_first_seen_listing({'list_time':'2026-12-02T13:13:26Z'}, checked)
    assert not _fresh_first_seen_listing({'list_time':'2026-12-02T15:56:59Z'}, checked)
    assert _fresh_first_seen_listing({'list_time':'2026-12-02T15:57:00Z'}, checked)
    assert _fresh_first_seen_listing({'list_time':'2026-12-02T16:01:00Z'}, checked)
    assert _fresh_first_seen_listing({'list_time':'2026-12-03T08:01:00Z'}, '2026-12-03T08:05:00Z')
    assert not _fresh_first_seen_listing({'list_time':'2026-12-02T15:30:00Z'}, '2026-12-03T08:05:00Z')


def test_post_cutoff_real_edit_of_pre_cutoff_listing_still_audited(monkeypatch):
    import radar.store as store
    monkeypatch.setattr(store, 'now', lambda: '2026-12-02T16:05:00Z')
    raw = {'list_time':'2026-12-02T13:13:26Z'}
    old = old_row(ad_id='1', fingerprint='old', raw_json=json.dumps(raw))
    db = RecordingDB(old)
    changed = store.save_kufar(db, [listing(rooms=2, raw=raw)], 'p')
    assert [x.ad_id for x in changed] == ['1']
