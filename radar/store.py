import json, hashlib, secrets
from datetime import datetime, timezone
from .models import KufarListing, BirListing
from .years import kufar_year, bir_year, verified_bir_year

class InvalidKufarSnapshot(RuntimeError):
    """The incoming profile snapshot failed the existing size guard."""

def now(): return datetime.now(timezone.utc).isoformat()
def fp(v): return hashlib.sha256(json.dumps(v,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()

def _query_paged(db, table, where='', params=(), order='rowid', page_size=50):
    """Bound D1 API response size while preserving every stored record.

    Avoid fetching a whole history table in one Cloudflare API response
    (Cloudflare D1 limits each response to 50 MB).
    """
    if order in ('ad_id', 'object_key'):
        # Both columns are unique primary keys. Seek beyond the last delivered
        # key instead of rereading/sorting every skipped OFFSET prefix.
        cursor = None
        rows = []
        while True:
            conditions = [f'({where})'] if where else []
            values = list(params)
            if cursor is not None:
                conditions.append(f'{order}>?')
                values.append(cursor)
            query = f'SELECT * FROM {table}'
            if conditions:
                query += ' WHERE ' + ' AND '.join(conditions)
            query += f' ORDER BY {order} LIMIT ?'
            chunk = db.query(query, [*values, page_size])
            rows.extend(chunk)
            if len(chunk) < page_size:
                return rows
            next_cursor = chunk[-1].get(order)
            if next_cursor is None or next_cursor == cursor:
                raise RuntimeError('Stored-record cursor did not advance; partial snapshot refused')
            cursor = next_cursor

    # Retain the generic path for callers without a declared unique key.
    offset = 0
    rows = []
    query = f'SELECT * FROM {table}' + (f' WHERE {where}' if where else '') + f' ORDER BY {order} LIMIT ? OFFSET ?'
    while True:
        chunk = db.query(query, [*params, page_size, offset])
        rows.extend(chunk)
        if len(chunk) < page_size:
            return rows
        offset += len(chunk)


def _stored_raw(db, raw):
    value=json.dumps(raw,ensure_ascii=False)
    encode=getattr(db,'encode_raw',None)
    return encode(value) if callable(encode) else value

def load_current_kufar(db,profile_id):
    return {r['ad_id']:r for r in _query_paged(db,'kufar_ads','profile_id=?',(profile_id,),'ad_id')}

def _same(a,b):
    if a is None or b is None:
        return a is b
    try:
        return float(a)==float(b)
    except (TypeError,ValueError):
        return str(a)==str(b)

def _raw_dict(raw):
    if isinstance(raw,dict):
        return raw
    try:
        value=json.loads(raw or '{}')
        return value if isinstance(value,dict) else {}
    except (TypeError,ValueError):
        return {}

def _raw_list_time(raw):
    return _raw_dict(raw).get('list_time')

def _paid_services(raw):
    """Canonical active paid-promotion state from Kufar.

    False/null/empty values are omitted so an older snapshot without a
    paid_services block is equivalent to a current snapshot where every
    promotion flag is off. Any active/meaningful field is retained, including
    future Kufar promotion types we do not know about yet.
    """
    paid=_raw_dict(raw).get('paid_services')
    if not isinstance(paid,dict):
        return {}

    def meaningful(value):
        if value is None or value is False or value=='':
            return None
        if isinstance(value,dict):
            cleaned={str(k):meaningful(v) for k,v in value.items()}
            return {k:v for k,v in cleaned.items() if v is not None and v!=[] and v!={}}
        if isinstance(value,list):
            cleaned=[meaningful(v) for v in value]
            return [v for v in cleaned if v is not None and v!=[] and v!={}]
        return value

    cleaned=meaningful(paid)
    return cleaned if isinstance(cleaned,dict) else {}

def _source_price(raw):
    if not isinstance(raw,dict):
        try: raw=json.loads(raw or '{}')
        except (TypeError,ValueError): return None
    currency=str(raw.get('currency') or '').upper()
    if not currency:
        return None
    for row in raw.get('calculator') or []:
        if str(row.get('currency') or '').upper()==currency:
            try: return currency,float(row.get('price'))/100.0
            except (TypeError,ValueError): return None
    return None

def price_change_relevant(old,new):
    """Ignore exchange-rate noise while the listing's original price is unchanged."""
    old_source=_source_price(old.get('raw_json'))
    new_source=_source_price(new.raw)
    if old_source and new_source:
        return old_source != new_source
    old_byn, new_byn=old.get('price_byn'),new.price_byn
    if old_byn is not None and new_byn is not None:
        try: return abs(float(old_byn)-float(new_byn))>1.0
        except (TypeError,ValueError): return str(old_byn)!=str(new_byn)
    old_eur,new_eur=old.get('price_eur'),new.price_eur
    if old_eur is None or new_eur is None:
        return old_eur is not new_eur
    try:
        base=max(abs(float(old_eur)),1.0)
        return abs(float(old_eur)-float(new_eur))/base>=0.01
    except (TypeError,ValueError):
        return str(old_eur)!=str(new_eur)

def kufar_change_relevant(old,new):
    """Return True only for changes that should trigger a fresh BIR audit.

    Relevant triggers are:
      * a genuinely new listing;
      * price change;
      * area change;
      * room-count change;
      * Kufar list_time change (used as the signal that an old ad was raised);
      * paid promotion state change (VIP/highlight/pole position/etc.).

    A previously known ad that merely disappears from one source snapshot and
    later reappears with the same relevant values is reactivated silently.
    Floor, address and title changes are deliberately ignored.
    """
    if not old:
        return True
    if not _same(old.get('area'),new.area):
        return True
    if not _same(old.get('rooms'),new.rooms):
        return True
    if kufar_year(old.get('raw_json')) != kufar_year(new.raw):
        return True
    if _raw_list_time(old.get('raw_json')) != _raw_list_time(new.raw):
        return True
    if _paid_services(old.get('raw_json')) != _paid_services(new.raw):
        return True
    return price_change_relevant(old,new)

# User-approved no-replay boundary: 2026-12-02 18:57 Minsk.
# Retain historical data and normal subsequent-change detection.
KUFAR_NO_REPLAY_BEFORE = datetime(2026, 12, 2, 15, 57, 0, tzinfo=timezone.utc)


def _fresh_first_seen_listing(raw, checked_at):
    """A first sighting is actionable only when Kufar dates the card today.

    Older cards newly entering crawler coverage seed history silently. Later
    real edits (price, area, rooms, promotion or list_time) remain actionable.
    """
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    date_text = _raw_list_time(raw)
    if not date_text:
        return False
    try:
        dt = datetime.fromisoformat(str(date_text).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        checked = datetime.fromisoformat(str(checked_at).replace('Z', '+00:00'))
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
        minsk = ZoneInfo('Europe/Minsk')
        if checked >= KUFAR_NO_REPLAY_BEFORE and dt < KUFAR_NO_REPLAY_BEFORE:
            return False
        return dt.astimezone(minsk).date() == checked.astimezone(minsk).date()
    except (ValueError, TypeError, OverflowError):
        return False


# The certificate covers an exact source snapshot, and is valid only while
# the corresponding operational stock has not been modified. Invalidation
# is enforced inside SQLite, including writes from maintenance or other tools.
_KUFAR_GUARD_PREFIX = 'kufar_snapshot_guard_v1:'
_KUFAR_GUARD_TRIGGERS = (
    ('kufar_snapshot_guard_v1_insert', f"""
        CREATE TRIGGER IF NOT EXISTS kufar_snapshot_guard_v1_insert
        AFTER INSERT ON kufar_ads WHEN NEW.active=1
        BEGIN
          DELETE FROM state WHERE key='{_KUFAR_GUARD_PREFIX}' || NEW.profile_id;
        END"""),
    ('kufar_snapshot_guard_v1_update', f"""
        CREATE TRIGGER IF NOT EXISTS kufar_snapshot_guard_v1_update
        AFTER UPDATE ON kufar_ads WHEN OLD.active=1 OR NEW.active=1
        BEGIN
          DELETE FROM state WHERE key IN (
            '{_KUFAR_GUARD_PREFIX}' || OLD.profile_id,
            '{_KUFAR_GUARD_PREFIX}' || NEW.profile_id
          );
        END"""),
    ('kufar_snapshot_guard_v1_delete', f"""
        CREATE TRIGGER IF NOT EXISTS kufar_snapshot_guard_v1_delete
        AFTER DELETE ON kufar_ads WHEN OLD.active=1
        BEGIN
          DELETE FROM state WHERE key='{_KUFAR_GUARD_PREFIX}' || OLD.profile_id;
        END"""),
)


def _kufar_guard_ready(db):
    """Ensure invalidation exists before trusting any persisted certificate.

    Recreating a missing guard invalidates every earlier certificate. A DDL
    failure is an optimization failure only; the original full scan remains
    available. Check once per D1 instance, not once per profile.
    """
    ready=getattr(db,'_kufar_guard_ready',None)
    if ready is not None:
        return ready
    names=[name for name,_ in _KUFAR_GUARD_TRIGGERS]
    try:
        marks=','.join('?' for _ in names)
        sql=f"SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='kufar_ads' AND name IN ({marks})"
        found={row['name'] for row in db.query(sql,names)}
        if found != set(names):
            db.batch([
                ("DELETE FROM state WHERE key>=? AND key<?",
                 [_KUFAR_GUARD_PREFIX,_KUFAR_GUARD_PREFIX[:-1]+';']),
                *[(ddl,[]) for _,ddl in _KUFAR_GUARD_TRIGGERS],
            ])
            found={row['name'] for row in db.query(sql,names)}
        ready=found==set(names)
    except Exception as exc:
        print(f'KUFAR_SNAPSHOT_GUARD_UNAVAILABLE type={type(exc).__name__}')
        ready=False
    db._kufar_guard_ready=ready
    return ready


def _snapshot_certificate(items,profile_id):
    """Hash complete incoming records, not just dates or price fingerprints.

    Duplicate/misowned IDs are not certified. A daily full reconciliation
    bounds the lifetime of any certificate even if storage was maintained
    outside the normal workflow. Item ordering alone is irrelevant.
    """
    ids=set()
    for item in items:
        if item.ad_id in ids or str(item.profile_id)!=str(profile_id):
            return None
        ids.add(item.ad_id)
    digest=hashlib.sha256()
    for item in sorted(items,key=lambda x:x.ad_id):
        value=json.dumps(vars(item),sort_keys=True,ensure_ascii=False,
                         separators=(',',':'),default=str).encode('utf-8')
        digest.update(str(len(value)).encode('ascii')+b':'+value)
    return f'valid:{now()[:10]}:{len(items)}:{digest.hexdigest()}'


def save_kufar(db,items,profile_id,*,return_previous_count=False):
    # Production explicitly exposes this capability; legacy/mock DB callers
    # retain the original implementation and return contract.
    if getattr(db,'supports_kufar_snapshot_guard',False) is not True:
        return _save_kufar_full(db,items,profile_id,return_previous_count=return_previous_count)
    cert=_snapshot_certificate(items,profile_id)
    if cert is None or not _kufar_guard_ready(db):
        return _save_kufar_full(db,items,profile_id,return_previous_count=return_previous_count)
    key=_KUFAR_GUARD_PREFIX+str(profile_id)
    if db.get_state(key)==cert:
        print(f'KUFAR_LOCAL_SNAPSHOT_REUSED profile={profile_id} items={len(items)}')
        return ([],len(items)) if return_previous_count else []

    # Publish a unique provisional marker before reading any local rows.
    # Any insert, active update or delete removes it, even if performed
    # concurrently. We may certify only a no-write reconciliation; a
    # changed profile is scanned normally again on its next appearance.
    marker='checking:'+secrets.token_hex(16)
    db.set_state(key,marker)
    def certify_no_writes():
        db.execute('UPDATE state SET value=?,updated_at=? WHERE key=? AND value=?',
                   [cert,now(),key,marker])
    return _save_kufar_full(db,items,profile_id,return_previous_count=return_previous_count,
                            _on_no_writes=certify_no_writes)


def _save_kufar_full(db,items,profile_id,*,return_previous_count=False,_on_no_writes=None):
    # Read active stock plus only historical IDs present in this incoming snapshot.
    # Preserve the global primary-key lookup within the same profile.
    cur={r['ad_id']:r for r in _query_paged(db,'kufar_ads','profile_id=? AND active=1',(profile_id,),'ad_id')}
    prev_active=sum(1 for r in cur.values() if r.get('active'))
    if prev_active>=50 and len(items)<int(prev_active*0.70):
        raise InvalidKufarSnapshot(f'Invalid Kufar snapshot: got {len(items)}, previous active {prev_active}')
    missing_ids=list(dict.fromkeys(x.ad_id for x in items if x.ad_id not in cur))
    for i in range(0,len(missing_ids),75):
        part=missing_ids[i:i+75]
        marks=','.join('?' for _ in part)
        for r in db.query(f'SELECT * FROM kufar_ads WHERE profile_id=? AND active=0 AND ad_id IN ({marks})',[profile_id,*part]):
            cur[r['ad_id']]=r
    ts=now(); changed=[]; seen=set(); stm=[]

    for x in items:
        seen.add(x.ad_id)
        f=fp([_source_price(x.raw) or (x.price_eur,x.price_byn),x.area,x.rooms,kufar_year(x.raw),_raw_list_time(x.raw),_paid_services(x.raw)])
        old=cur.get(x.ad_id)
        data_changed=(not old or not old.get('active') or kufar_change_relevant(old,x))
        if not data_changed:
            continue

        audit_changed=kufar_change_relevant(old,x) and (old is not None or _fresh_first_seen_listing(x.raw,ts))
        if audit_changed:
            changed.append(x)
        stm.append(("""INSERT INTO kufar_ads(ad_id,profile_id,url,active,first_seen_at,last_seen_at,price_eur,price_byn,area,rooms,floor,address,title,fingerprint,raw_json)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(ad_id) DO UPDATE SET url=excluded.url,active=1,last_seen_at=excluded.last_seen_at,price_eur=excluded.price_eur,price_byn=excluded.price_byn,area=excluded.area,rooms=excluded.rooms,floor=excluded.floor,address=excluded.address,title=excluded.title,fingerprint=excluded.fingerprint,raw_json=excluded.raw_json""",
          [x.ad_id,profile_id,x.url,1,(old or {}).get('first_seen_at',ts),ts,x.price_eur,x.price_byn,x.area,x.rooms,x.floor,x.address,x.title,f,_stored_raw(db,x.raw)]))
        if audit_changed:
            stm.append(('INSERT INTO kufar_versions(ad_id,observed_at,price_eur,price_byn,area,rooms,floor,address,title,fingerprint,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
              [x.ad_id,ts,x.price_eur,x.price_byn,x.area,x.rooms,x.floor,x.address,x.title,f,_stored_raw(db,x.raw)]))

    for aid,old in cur.items():
        if old.get('active') and aid not in seen:
            stm.append(('UPDATE kufar_ads SET active=0,last_seen_at=? WHERE ad_id=?',[ts,aid]))

    for i in range(0,len(stm),75): db.batch(stm[i:i+75])
    # Even when a legacy UPSERT touches a different profile's global ad ID,
    # an attempted write must never certify this profile.
    if not stm and _on_no_writes is not None:
        _on_no_writes()
    return (changed,prev_active) if return_previous_count else changed

def _active_bir_rows(db):
    # idx_bir_active includes rowid implicitly. Seek on rowid so each page
    # reads the next index range rather than re-sorting the entire active set.
    cursor=None
    while True:
        sql='SELECT rowid AS _radar_cursor,* FROM bir_objects WHERE active=1'
        params=[]
        if cursor is not None:
            sql+=' AND rowid>?'
            params.append(cursor)
        rows=db.query(sql+' ORDER BY rowid LIMIT ?',[*params,50])
        for row in rows:
            yield row
        if len(rows)<50:
            return
        next_cursor=rows[-1]['_radar_cursor']
        if cursor is not None and next_cursor<=cursor:
            raise RuntimeError('BIR active cursor did not advance')
        cursor=next_cursor


def save_bir(db,items):
    # Read the active baseline once. Old absent objects only matter when the
    # same identity actually returns in this incoming snapshot.
    cur={r['object_key']:r for r in _active_bir_rows(db)}
    ts=now(); seen=set(); stm=[]
    prev_active=len(cur)
    if len(items)<20 or (prev_active>=50 and len(items)<int(prev_active*0.70)):
        raise RuntimeError(f'Invalid Bir snapshot: got {len(items)}, previous active {prev_active}')
    missing_ids=list(dict.fromkeys(x.object_key for x in items if x.object_key not in cur))
    for i in range(0,len(missing_ids),75):
        part=missing_ids[i:i+75]
        marks=','.join('?' for _ in part)
        for r in db.query(f'SELECT * FROM bir_objects WHERE active=0 AND object_key IN ({marks})',part):
            cur[r['object_key']]=r

    for x in items:
        seen.add(x.object_key); old=cur.get(x.object_key)
        data_changed=(not old or any(old.get(k)!=v for k,v in [
            ('building_name',x.building_name),
            ('price_regular_eur',x.price_regular_eur),
            ('price_fast_eur',x.price_fast_eur),
            ('area',x.area),
            ('rooms',x.rooms),
            ('floor',x.floor),
            ('official_address',x.official_address)
        ]))
        if old and (bir_year(old.get('raw_json')) != bir_year(x.raw) or verified_bir_year(old.get('raw_json')) != verified_bir_year(x.raw)):
            data_changed=True
        reappeared=bool(old and not old.get('active'))
        if not data_changed and not reappeared:
            continue

        stm.append(("""INSERT INTO bir_objects(object_key,building_name,official_address,unit_no,active,first_seen_at,last_seen_at,price_regular_eur,price_fast_eur,area,rooms,floor,raw_json)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(object_key) DO UPDATE SET building_name=excluded.building_name,official_address=excluded.official_address,unit_no=excluded.unit_no,active=1,last_seen_at=excluded.last_seen_at,price_regular_eur=excluded.price_regular_eur,price_fast_eur=excluded.price_fast_eur,area=excluded.area,rooms=COALESCE(excluded.rooms,bir_objects.rooms),floor=excluded.floor,raw_json=excluded.raw_json""",
          [x.object_key,x.building_name,x.official_address,x.unit_no,1,(old or {}).get('first_seen_at',ts),ts,x.price_regular_eur,x.price_fast_eur,x.area,x.rooms,x.floor,_stored_raw(db,x.raw)]))
        if data_changed:
            stm.append(('INSERT INTO bir_versions(object_key,observed_at,price_regular_eur,price_fast_eur,area,rooms,floor,official_address,raw_json) VALUES(?,?,?,?,?,?,?,?,?)',
              [x.object_key,ts,x.price_regular_eur,x.price_fast_eur,x.area,x.rooms,x.floor,x.official_address,_stored_raw(db,x.raw)]))

    previous_good=db.get_state('last_bir_success') or ts
    for key,old in cur.items():
        if old.get('active') and key not in seen:
            stm.append(('UPDATE bir_objects SET active=0,last_seen_at=? WHERE object_key=?',[previous_good,key]))

    for i in range(0,len(stm),75): db.batch(stm[i:i+75])

def current_bir(db):
    out=[]
    for r in _query_paged(db,'bir_objects','active=1',order='object_key'):
        raw={}
        try: raw=json.loads(r.get('raw_json') or '{}')
        except: pass
        out.append(BirListing(r['object_key'],r.get('building_name'),r.get('official_address'),r.get('unit_no'),r.get('price_regular_eur'),r.get('price_fast_eur'),r.get('area'),r.get('rooms'),r.get('floor'),raw))
    return out

def current_kufar(db,profile_id):
    out=[]
    for r in _query_paged(db,'kufar_ads','active=1 AND profile_id=?',(profile_id,),'ad_id'):
        raw={}
        try: raw=json.loads(r.get('raw_json') or '{}')
        except: pass
        out.append(KufarListing(r['ad_id'],r.get('url') or '',profile_id,r.get('price_eur'),r.get('price_byn'),r.get('area'),r.get('rooms'),r.get('floor'),r.get('address'),r.get('title'),raw))
    return out


def inactive_bir(db):
    out=[]
    for r in _query_paged(db,'bir_objects','active=0',order='object_key'):
        raw={}
        try: raw=json.loads(r.get('raw_json') or '{}')
        except: pass
        out.append(BirListing(r['object_key'],r.get('building_name'),r.get('official_address'),r.get('unit_no'),r.get('price_regular_eur'),r.get('price_fast_eur'),r.get('area'),r.get('rooms'),r.get('floor'),raw))
    return out
