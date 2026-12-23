import json, os, re
from html import unescape
from datetime import datetime, timezone, timedelta

from radar.raw_payload import decode_raw
from .d1 import D1
from .models import BirListing, KufarListing


HISTORY_DB_ID = os.getenv(
    'CF_HISTORY_D1_DATABASE_ID',
    '7a01f5dc-f5f3-4ce7-a341-86f2381f702a',
)
MAX_BIR_AGE = timedelta(minutes=35)
MAX_KUFAR_AGE = timedelta(minutes=75)
HALF_HOUR_PROFILES = frozenset(('11077002','11080367','8517496','11162944','10704279'))

def kufar_interval_minutes(profile_id):
    pid = str(profile_id)
    return 15 if pid == '11093294' else 30 if pid in HALF_HOUR_PROFILES else 60

def kufar_max_age(profile_id):
    # One scheduler tick of grace; health monitoring reports overdue profiles.
    return timedelta(minutes=kufar_interval_minutes(profile_id) + 15)


def history_db():
    return D1(HISTORY_DB_ID)


def _parse_ts(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    except (TypeError, ValueError):
        return None


def latest_bir_scan(db):
    rows = db.query(
        "SELECT checked_at,parsed_count FROM bir_scans "
        "WHERE status='ok' ORDER BY checked_at DESC LIMIT 1"
    )
    if not rows:
        raise RuntimeError('New BIR history has no successful scan')
    row = rows[0]
    checked = _parse_ts(row.get('checked_at'))
    if not checked:
        raise RuntimeError('New BIR history returned invalid scan time')
    age = datetime.now(timezone.utc) - checked.astimezone(timezone.utc)
    if age > MAX_BIR_AGE:
        latest = db.query(
            'SELECT status,error FROM bir_scans ORDER BY checked_at DESC LIMIT 1'
        )
        failure = latest[0] if latest else {}
        if failure.get('status') == 'rejected' and 'exceeded D1\'s free tier daily row write limit' in str(failure.get('error') or ''):
            raise RuntimeError('D1_QUOTA_PAUSE: BIR history cannot update until the UTC reset')
        raise RuntimeError(
            f'New BIR history is stale: last successful scan {row.get("checked_at")}'
        )
    return row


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


def load_bir_snapshot(db, *, skip_checked_at=None):
    scan = latest_bir_scan(db)
    # Always validate freshness, including the stale/quota failure path,
    # before considering a previously imported successful scan reusable.
    if skip_checked_at and str(scan.get('checked_at')) == str(skip_checked_at):
        return None, scan.get('checked_at')
    rows = db.query(
        "SELECT id,house,listing_json,detail_json,detail_fetched_at "
        "FROM bir_objects WHERE present=1"
    )
    items = []
    for row in rows:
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

        items.append(BirListing(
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
        ))
    return items, scan.get('checked_at')


def load_kufar_profile_snapshot(db, profile_id):
    state_rows = db.query(
        "SELECT cursor,last_cycle_at,last_success_at FROM kufar_bridge_state "
        "WHERE profile_id=? LIMIT 1",
        [str(profile_id)],
    )
    if not state_rows:
        raise RuntimeError(f'New Kufar bridge has no state for profile {profile_id}')
    state = state_rows[0]
    completed = _parse_ts(state.get('last_cycle_at'))
    success = _parse_ts(state.get('last_success_at'))
    if not completed:
        raise RuntimeError(
            f'New Kufar bridge has not completed a full cycle for profile {profile_id}'
        )
    if not success or datetime.now(timezone.utc) - success.astimezone(timezone.utc) > kufar_max_age(profile_id):
        latest = db.query(
            'SELECT status,error FROM kufar_import_scans WHERE profile_id=? '
            'ORDER BY observed_at DESC LIMIT 1', [str(profile_id)]
        )
        failure = latest[0] if latest else {}
        if failure.get('status') == 'rejected' and 'exceeded D1\'s free tier daily row write limit' in str(failure.get('error') or ''):
            raise RuntimeError(f'D1_QUOTA_PAUSE: Kufar bridge cannot update profile {profile_id} until the UTC reset')
        raise RuntimeError(
            f'New Kufar bridge is stale for profile {profile_id}: '
            f'last success {state.get("last_success_at")}'
        )

    rows = db.query(
        "SELECT ad_id,profile_id,url,price_eur,price_byn,area,rooms,floor,"
        "address,title,list_time,raw_json "
        "FROM kufar_ads_live WHERE profile_id=? AND present=1",
        [str(profile_id)],
    )
    items = []
    for row in rows:
        try:
            raw = decode_raw(row.get('raw_json'))
        except (TypeError, ValueError) as exc:
            # Never convert an invalid compressed payload to an empty listing.
            if any(marker in str(row.get('raw_json') or '') for marker in ('_radar_raw_v', '_radar_raw_ref', '_radar_return_sha256')):
                raise RuntimeError('Invalid compressed bridge payload') from exc
            raw = {}
        if row.get('list_time') and not raw.get('list_time'):
            raw['list_time'] = row.get('list_time')
        raw['source'] = 'kufar-bir-bridge'
        items.append(KufarListing(
            ad_id=str(row['ad_id']),
            url=row.get('url') or f"https://re.kufar.by/vi/{row['ad_id']}",
            profile_id=str(row.get('profile_id') or profile_id),
            price_eur=row.get('price_eur'),
            price_byn=row.get('price_byn'),
            area=row.get('area'),
            rooms=row.get('rooms'),
            floor=row.get('floor'),
            address=row.get('address'),
            title=row.get('title'),
            raw=raw,
        ))
    return items, state
