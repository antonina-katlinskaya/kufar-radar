"""Canonical, versioned BIR export shared by Kufar and Realt.
No D1 access: the already validated rows are supplied by the caller.
"""
import json, re, math
from html import unescape
from datetime import datetime, timezone, timedelta
from radar.models import BirListing

PRICE_SOURCE='current_bir_listing_v1'
FIELDS=('object_key','building_name','official_address','unit_no','price_regular_eur','price_fast_eur','area','rooms','floor')

# The BIR search table is refreshed at every successful scan; apartment detail
# cards are refreshed only 24 at a time and may retain old non-promotional prices.
# In particular, 'Акция 2026' can override the old Rassrochka10_cena value.
# Select the GREEN TOTAL EUR price cell, not the green EUR/m2 cell.
_BIR_CELL_RE = re.compile(r'<td\b([^>]*)>(.*?)</td\s*>', re.I | re.S)
_BIR_TPRICE_RE = re.compile(r'<span\b[^>]*\btprice\b[^>]*>(.*?)</span\s*>', re.I | re.S)
_BIR_EUR_RE = re.compile(r'(\d[\d\s.,]*)\s*€')


def current_bir_special_price(listing, object_id='unknown'):
    """Read the latest fast-payment EUR price from a verified BIR table row.

    Fail closed if the structure is unrecognized. Falling back to a stale detail
    price could generate false accusations of absent room/area/price tuples.
    """
    html = listing.get('raw_html') or ''
    found = []
    for attrs, body in _BIR_CELL_RE.findall(html):
        if not re.search(r'\bitem__price\b', attrs, re.I):
            continue
        if not re.search(r'\bflat\b', attrs, re.I):
            continue
        if '#007952' not in attrs.lower():
            continue
        if re.search(r'\bcolumnMobHidden\b', attrs, re.I):
            continue
        prices = _BIR_TPRICE_RE.findall(body)
        if len(prices) != 1:
            continue
        displayed = unescape(re.sub(r'<[^>]+>', '', prices[0]))
        match = _BIR_EUR_RE.search(displayed)
        if not match:
            continue
        try:
            amount = float(''.join(match.group(1).split()).replace(',', '.'))
        except ValueError:
            continue
        found.append(amount)

    if len(found) != 1:
        raise RuntimeError(
            f'Cannot verify current BIR special EUR price for {object_id}: '
            f'found {len(found)} eligible total-price cells'
        )
    return found[0]


def listing_from_history(row):
    try:
        detail = json.loads(row.get('detail_json') or '{}')
    except (TypeError, ValueError):
        detail = {}
    try:
        listing = json.loads(row.get('listing_json') or '{}')
    except (TypeError, ValueError):
        listing = {}

    raw = dict(detail)
    raw['history_listing'] = listing
    raw['detail_fetched_at'] = row.get('detail_fetched_at')
    raw['source'] = 'bir-history-residential'
    raw['detail_special_price_eur'] = detail.get('Rassrochka10_cena')
    current_special = current_bir_special_price(listing, str(row['id']))
    raw['special_price_source'] = 'current_bir_listing'

    return BirListing(
        object_key=str(row['id']),
        building_name=row.get('house') or detail.get('nomerDoma'),
        official_address=detail.get('adres') or detail.get('address'),
        unit_no=(
            str(detail.get('nomerPomeschenia'))
            if detail.get('nomerPomeschenia') is not None
            else str(listing.get('number'))
            if listing.get('number') is not None
            else None
        ),
        price_regular_eur=detail.get('cena'),
        price_fast_eur=current_special,
        area=detail.get('obschPloschad'),
        rooms=detail.get('comnat'),
        floor=detail.get('etaj'),
        raw=raw,
    )


def timestamp(value):
    dt=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    if dt.tzinfo is None:
        raise RuntimeError('BIR snapshot timestamp lacks timezone')
    return dt

def snapshot_payload(items,checked_at,now=None):
    now=now or datetime.now(timezone.utc)
    data={'schema':1,'complete':True,'checked_at':checked_at,'exported_at':now.isoformat(),
          'source':'existing Bir history scan','price_source':PRICE_SOURCE,
          'items':[{k:getattr(item,k) for k in FIELDS} for item in items]}
    validate_snapshot(data,now=now)
    return data

def validate_snapshot(data,now=None):
    now=now or datetime.now(timezone.utc)
    if data.get('schema')!=1 or data.get('complete') is not True or data.get('price_source')!=PRICE_SOURCE:
        raise RuntimeError('BIR shared snapshot missing verified current price')
    if not timedelta(minutes=-5)<=now-timestamp(data['checked_at'])<=timedelta(minutes=35):
        raise RuntimeError('BIR shared snapshot stale or future')
    rows=data.get('items') or []
    if not rows or len({x['object_key'] for x in rows})!=len(rows):
        raise RuntimeError('BIR shared snapshot empty or duplicate')
    for row in rows:
        try:
            price=float(row['price_fast_eur'])
            if not row['object_key'] or not math.isfinite(price) or price<=0:
                raise ValueError('invalid price or identity')
        except (KeyError,TypeError,ValueError) as exc:
            raise RuntimeError('BIR shared snapshot has invalid current price') from exc
    return data

def can_reuse(data,checked_at,now=None):
    try:
        validate_snapshot(data,now=now)
        return timestamp(data['checked_at'])>=timestamp(checked_at)
    except (ValueError,TypeError,KeyError,RuntimeError):
        return False


def publish_shared_bir(items, checked_at, token, *, request=None):
    """CAS-write the existing compact GitHub snapshot, never touch D1."""
    import base64
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    if not token:
        raise RuntimeError('GitHub token missing')
    path='/contents/realt_state/bir.json'
    branch='realt-bir-snapshot'
    if request is None:
        def request(method,url,body=None):
            req=Request('https://api.github.com/repos/antonina-katlinskaya/kufar-radar'+url,
                        data=json.dumps(body).encode() if body is not None else None,
                        method=method,headers={'Authorization':'Bearer '+token,
                        'Accept':'application/vnd.github+json','User-Agent':'shared-bir-snapshot',
                        'Content-Type':'application/json'})
            try:
                with urlopen(req,timeout=30) as response:
                    return json.load(response)
            except HTTPError as exc:
                raise RuntimeError(f'GitHub snapshot request failed: HTTP {exc.code}') from None
    current=request('GET',path+'?ref='+branch)
    if current.get('encoding')!='base64' or not current.get('content') or not current.get('sha'):
        raise RuntimeError('Existing shared snapshot not readable; refusing overwrite')
    old=json.loads(base64.b64decode(current['content']))
    if can_reuse(old,checked_at):
        return 'reused'
    if old.get('checked_at') and timestamp(old['checked_at'])>timestamp(checked_at):
        raise RuntimeError('A newer export already exists; refusing older overwrite')
    value=snapshot_payload(items,checked_at)
    encoded=json.dumps(value,ensure_ascii=False,separators=(',',':')).encode()
    if len(encoded)>900_000:
        raise RuntimeError('Shared snapshot exceeds existing GitHub state size budget')
    result=request('PUT',path,{'branch':branch,'sha':current['sha'],
        'message':'Bir: persist shared verified snapshot [skip ci]',
        'content':base64.b64encode(encoded).decode()})
    if not result.get('content',{}).get('sha'):
        raise RuntimeError('GitHub snapshot write not confirmed')
    return 'published'
