"""Send new Kufar/Bir price discrepancies through the existing Kufar Radar bot."""
import json
from html import escape
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from radar.raw_payload import decode_raw
from .split_reads import read_changed_matches


MINSK = ZoneInfo('Europe/Minsk')
HOUSE_NAMES = {
    '4.2': 'Эверест', '11.1': 'Каспиан', '11.2': 'Медитерранеан',
    '21.1': 'Континенталь', '22.7': 'София',
    '24.2.1': 'Лира', '24.2.2': 'Орион', '24.2.3': 'Андромеда',
    '24.2.4': 'Сириус', '24.2.5': 'Вега',
    '27.5': 'Калемегдан', '27.6': 'Сад Эрмитаж', '27.11.1': 'Штадт Парк',
}


def whole(value):
    from decimal import Decimal, ROUND_HALF_UP
    return int(Decimal(str(value)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def euros(value):
    return f'{whole(value):,}'.replace(',', ' ') + ' €'


def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(MINSK)
    except (TypeError, ValueError):
        return None


def local_time(value):
    dt = parse_time(value)
    return dt.strftime('%d.%m.%Y %H:%M') if dt else 'не указано'


def listing_date(raw, list_time):
    data = decode_raw(raw)
    placed = parse_time(list_time)
    updated = None
    for key in ('update_time', 'last_update_time', 'updated_at', 'modified_at'):
        candidate = parse_time(data.get(key))
        if candidate and (updated is None or candidate > updated):
            updated = candidate
    if updated and (placed is None or updated > placed):
        return 'Дата обновления', updated.strftime('%d.%m.%Y %H:%M')
    return 'Дата размещения', placed.strftime('%d.%m.%Y %H:%M') if placed else 'не указано'


def contact(raw, fallback):
    data = decode_raw(raw)
    params = data.get('account_parameters') or []
    for key in ('contact_person', 'name'):
        for item in params:
            if item.get('p') == key and item.get('v'):
                return str(item['v'])
    return fallback if fallback and not fallback.startswith('account:') else 'контакт не указан'


def format_alert(row):
    bir, kufar = whole(row['bir_quick_eur']), whole(row['kufar_eur'])
    house = row['bir_house'] or 'Дом не указан'
    house_number = house.removeprefix('Дом ').strip()
    house_name = HOUSE_NAMES.get(house_number)
    house_label = f"{house_name} · дом {house_number}" if house_name else f"дом {house_number}"
    if row.get('kufar_area') is not None:
        area = str(row['kufar_area']).replace('.', ',')
        house_label += f" · {area} м²"
    date_label, date_value = listing_date(row['raw_json'], row['list_time'])
    return '\n'.join([
        '🟠 <b>ЦЕНА НА КУФАРЕ НИЖЕ Bir.by</b>',
        '',
        f"👤 <b>{escape(contact(row['raw_json'], row['profile_id']))}</b>",
        f"🏢 <b>{escape(house_label)}</b>",
        '',
        f'<b>Bir.by: {euros(bir)}</b> → <b>Куфар: {euros(kufar)}</b>',
        f'🟠 <b>Разница: {euros(bir-kufar)}</b>',
        f'{date_label}: {date_value}',
    ])


def buttons(ad_id, bir_id):
    return [[
        {'text': 'Открыть Куфар', 'url': f'https://re.kufar.by/vi/{ad_id}'},
        {'text': 'Открыть Bir.by', 'url': f'https://birby.by/object/{bir_id}/'},
    ]]


def main(*, owner_db, ads_db, bir_db, bridge_db, shared_db, telegram_factory, clock=None):
    """Isolated candidate: explicitly inject databases and delivery service."""
    chat = owner_db.get_state('telegram_chat_id')
    if not chat:
        raise RuntimeError('Личный чат старого бота не найден')
    db = bridge_db
    clock = clock or datetime.now(timezone.utc)
    run_started = clock.astimezone(timezone.utc).isoformat()
    state_rows = shared_db.query("SELECT value FROM service_state WHERE key='price_alerts_last_checked' LIMIT 1")
    since = state_rows[0]['value'] if state_rows else '1970-01-01T00:00:00+00:00'
    rows, deferred = read_changed_matches(ads_db, bir_db, bridge_db, since, run_started, with_deferred=True)
    queued = 0
    for row in rows:
        k, b = whole(row['kufar_eur']), whole(row['bir_quick_eur'])
        lower = int(k < b)
        prior = row['previous_bir_id']
        if prior == row['bir_id'] and row['previous_kufar'] == k and row['previous_bir'] == b and row['previous_lower'] == lower:
            continue
        statements = []
        if lower and row['review_status'] == 'PRICE_REVIEW':
            statements.append((
                "INSERT INTO kufar_price_alert_queue(ad_id,bir_id,kufar_eur,bir_eur,message,created_at,status) VALUES(?,?,?,?,?,datetime('now'),'pending')",
                [row['ad_id'], row['bir_id'], k, b, format_alert(row)],
            ))
            queued += 1
        statements.append((
            "INSERT INTO kufar_price_alert_state(ad_id,bir_id,kufar_eur,bir_eur,is_lower,updated_at) VALUES(?,?,?,?,?,datetime('now')) ON CONFLICT(ad_id) DO UPDATE SET bir_id=excluded.bir_id,kufar_eur=excluded.kufar_eur,bir_eur=excluded.bir_eur,is_lower=excluded.is_lower,updated_at=excluded.updated_at",
            [row['ad_id'], row['bir_id'], k, b, lower],
        ))
        db.batch(statements)

    local_now = clock.astimezone(MINSK)
    quiet_hours = not (8 <= local_now.hour < 22)
    # Detection and queue writes above continue overnight; only delivery waits.
    pending = [] if quiet_hours else db.query(
        "SELECT id,message,ad_id,bir_id,created_at FROM kufar_price_alert_queue WHERE status='pending' ORDER BY id LIMIT 10"
    )
    telegram = telegram_factory() if pending else None
    sent = 0
    for item in pending:
        detected = datetime.fromisoformat(str(item['created_at'])).replace(tzinfo=timezone.utc)
        original_time = detected.astimezone(MINSK).strftime('%d.%m.%Y %H:%M')
        message = item['message'] + f'\\n🕒 Обнаружено радаром: {original_time}'
        response = telegram.send(chat, message, keyboard=buttons(item['ad_id'], item['bir_id']), parse_mode='HTML')
        if not response.get('ok'):
            raise RuntimeError('Старый Telegram бот не подтвердил доставку')
        db.execute("UPDATE kufar_price_alert_queue SET status='sent',sent_at=datetime('now'),attempts=attempts+1,error=NULL WHERE id=?", [item['id']])
        sent += 1
    if quiet_hours:
        print('TELEGRAM_QUIET_HOURS: price alerts retained until 08:00 Minsk')
    # Keep the last successful detection watermark if matching is incomplete.
    # Otherwise the event behind a deferred job could fall outside the next scan.
    outstanding = ads_db.query("SELECT ad_id FROM pending_proposals ORDER BY version,ad_id LIMIT 1")
    held = bool(deferred or outstanding)
    if not held:
        shared_db.execute(
            "INSERT INTO service_state(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            ['price_alerts_last_checked', run_started, run_started],
        )
    print(f'Checked {len(rows)} changed matches; queued {queued}; sent {sent}; pending {max(0,len(pending)-sent)}')

    return {'checked':len(rows),'queued':queued,'sent':sent,'quiet_hours':quiet_hours,'deferred':len(deferred),'watermark_held':held}

