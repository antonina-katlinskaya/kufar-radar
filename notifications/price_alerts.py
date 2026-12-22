"""Send new Kufar/Bir price discrepancies through the existing Kufar Radar bot."""
import json
from html import escape
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from radar.raw_payload import decode_raw
from radar.d1 import D1
from radar.telegram import Telegram


NEW_DB_ID = 'd8dd0219-8070-4f48-980d-312eba26209e'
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


def new_database():
    db = D1()
    db.url = db.url.rsplit('/', 2)[0] + '/' + NEW_DB_ID + '/query'
    return db


def violation_chat(owner_db):
    """Resolve the sole business subscriber; never fall back to the owner."""
    owner = owner_db.get_state('telegram_chat_id')
    if not owner:
        raise RuntimeError('Личный чат владельца не настроен; отправка нарушений заблокирована')
    try:
        subscribers = json.loads(owner_db.get_state('telegram_chat_ids_v1', '[]') or '[]')
    except (TypeError, ValueError):
        raise RuntimeError('Некорректный список подписчиков; отправка нарушений заблокирована') from None
    if not isinstance(subscribers, list):
        raise RuntimeError('Некорректный список подписчиков; отправка нарушений заблокирована')
    recipients = list(dict.fromkeys(str(v).strip() for v in subscribers
                                    if v is not None and str(v).strip()
                                    and str(v).strip() != str(owner).strip()))
    if len(recipients) != 1:
        raise RuntimeError('Не определён единственный получатель нарушений; сообщения остаются в очереди')
    return recipients[0]


def deliver_price_alert(owner_db, db, telegram, item, chat):
    detected = datetime.fromisoformat(str(item['created_at'])).replace(tzinfo=timezone.utc)
    original_time = detected.astimezone(MINSK).strftime('%d.%m.%Y %H:%M')
    message = item['message'] + f'\n🕒 Обнаружено радаром: {original_time}'
    alert_id = f"kufar-price-alert:{item['id']}"
    # Reuse the main radar's delivery receipts to prevent repeats when the queue
    # acknowledgement fails and to make the actual destination auditable.
    existing = owner_db.query(
        'SELECT message_id FROM telegram_delivery_receipts WHERE alert_id=? AND chat_id=?',
        [alert_id, chat],
    )
    if not existing:
        response = telegram.send(chat, message, keyboard=buttons(item['ad_id'], item['bir_id']), parse_mode='HTML')
        if not response.get('ok') or not response.get('result', {}).get('message_id'):
            raise RuntimeError('Telegram не подтвердил доставку нарушения')
        owner_db.execute(
            'INSERT INTO telegram_delivery_receipts '
            '(alert_id,chat_id,message_id,queued_at,sent_at,category,text) '
            'VALUES(?,?,?,?,?,?,?) ON CONFLICT(alert_id,chat_id) DO NOTHING',
            [alert_id, chat, response['result']['message_id'], item['created_at'],
             datetime.now(timezone.utc).isoformat(), 'violation', message],
        )
    db.execute("UPDATE kufar_price_alert_queue SET status='sent',sent_at=datetime('now'),attempts=attempts+1,error=NULL WHERE id=?", [item['id']])


def main():
    owner_db = D1()
    db = new_database()
    run_started = datetime.now(timezone.utc).isoformat()
    state_rows = db.query("SELECT value FROM service_state WHERE key='price_alerts_last_checked' LIMIT 1")
    since = state_rows[0]['value'] if state_rows else '1970-01-01T00:00:00+00:00'
    rows = db.query("""
        WITH changed_ids AS (
            SELECT ad_id
            FROM kufar_bridge_events INDEXED BY kufar_bridge_events_time_ad
            WHERE observed_at > ?
            UNION ALL
            SELECT p.ad_id
            FROM bir_events e INDEXED BY bir_events_time_object
            JOIN kufar_match_proposals p INDEXED BY kufar_proposals_bir
              ON p.proposed_bir_id=e.object_id
            WHERE e.observed_at > ?
            UNION ALL
            SELECT ad_id
            FROM kufar_match_proposals INDEXED BY kufar_proposals_computed_ad
            WHERE computed_at > ?
        ),
        c AS (
            SELECT DISTINCT ad_id FROM changed_ids
        )
        SELECT k.ad_id,k.profile_id,p.proposed_bir_id AS bir_id,b.house AS bir_house,
               json_extract(b.detail_json,'$.nomerPomeschenia') AS unit_number,
               k.area AS kufar_area,k.rooms AS kufar_rooms,k.floor AS kufar_floor,k.address AS kufar_address,
               k.price_eur AS kufar_eur,json_extract(b.detail_json,'$.Rassrochka10_cena') AS bir_quick_eur,
               k.observed_at AS kufar_checked_at,b.detail_fetched_at AS bir_checked_at,
               CASE
                 WHEN ROUND(k.price_eur,0)<ROUND(json_extract(b.detail_json,'$.Rassrochka10_cena'),0) THEN 'PRICE_REVIEW'
                 WHEN ROUND(k.price_eur,0)>ROUND(json_extract(b.detail_json,'$.Rassrochka10_cena'),0) THEN 'PRICE_HIGHER'
                 ELSE 'NO_PRICE_GAP'
               END AS review_status,
               k.list_time,k.raw_json,
               a.bir_id AS previous_bir_id,a.kufar_eur AS previous_kufar,
               a.bir_eur AS previous_bir,a.is_lower AS previous_lower
        FROM c
        CROSS JOIN kufar_match_proposals p
        CROSS JOIN kufar_ads_live k
        CROSS JOIN bir_objects b
        LEFT JOIN kufar_reference_snapshot r ON r.ad_id=c.ad_id
        LEFT JOIN kufar_price_alert_state a ON a.ad_id=c.ad_id
        WHERE p.ad_id=c.ad_id AND p.level='ADDRESS_UNIQUE'
          AND k.ad_id=c.ad_id AND k.present=1 AND k.price_eur>0
          AND b.id=p.proposed_bir_id AND b.present=1
          AND (r.bir_id IS NULL OR r.bir_id=p.proposed_bir_id)
          AND json_extract(b.detail_json,'$.Rassrochka10_cena')>0
          AND json_extract(b.detail_json,'$.status')='Свободен'
          AND julianday('now')-julianday(k.observed_at)<2.0/24
          AND julianday('now')-julianday(b.detail_fetched_at)<1.0
    """, [since, since, since])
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

    local_now = datetime.now(MINSK)
    quiet_hours = not (8 <= local_now.hour < 22)
    # Detection and queue writes above continue overnight; only delivery waits.
    pending = [] if quiet_hours else db.query(
        "SELECT id,message,ad_id,bir_id,created_at FROM kufar_price_alert_queue WHERE status='pending' ORDER BY id LIMIT 10"
    )
    chat = violation_chat(owner_db) if pending else None
    telegram = Telegram() if pending else None
    sent = 0
    for item in pending:
        deliver_price_alert(owner_db, db, telegram, item, chat)
        sent += 1
    if quiet_hours:
        print('TELEGRAM_QUIET_HOURS: price alerts retained until 08:00 Minsk')
    db.execute(
        "INSERT INTO service_state(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
        ['price_alerts_last_checked', run_started, run_started],
    )
    print(f'Checked {len(rows)} changed matches; queued {queued}; sent {sent}; pending {max(0,len(pending)-sent)}')


if __name__ == '__main__':
    main()
