import asyncio, json, secrets, os
import html, re
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlparse
from .config import settings, KUFAR_PROFILES
from .d1 import D1
from .telegram import Telegram
from .store import save_kufar, save_bir, current_kufar, InvalidKufarSnapshot
from .source_snapshot import history_db, load_bir_snapshot, load_kufar_profile_snapshot
from .shared_bir import publish_shared_bir
from .audit import AuditSession, ignored_area_violation
from .matcher import area_close
from .navigation import CURRENT_BUTTON, MAIN_KEYBOARD, ensure_navigation

MINSK=ZoneInfo('Europe/Minsk')
CHECK_BUTTON='🔄 Проверить сейчас'
AMBIGUOUS_BUTTON='⚠️ Неоднозначные случаи'
# Legacy marker retained for /start compatibility; navigation retries are per-chat.
KEYBOARD_STATE='telegram_main_keyboard_v11_pinned_fallback_sent'
CONTROL_PANEL_STATE_PREFIX='telegram_control_panel_v1_'
SUBSCRIBERS_STATE='telegram_chat_ids_v1'
INVITE_TOKEN_STATE='telegram_invite_token_v1'
INVITE_NOTICE_STATE='telegram_sister_invite_v1_sent'
BOT_USERNAME='kufar_radarr_bot'

TITLES={
  'year':'Год сдачи дома на Kufar отличается от BIR',
  'price':'Цена на Kufar не совпадает с BIR',
  'area':'Расхождение по площади между Kufar и BIR',
  'rooms':'Расхождение по количеству комнат между Kufar и BIR',
  'floor':'Расхождение по этажу между Kufar и BIR',
  'address':'Расхождение по адресу между Kufar и BIR',
  'existence':'Объявление на Kufar не соответствует наличию на BIR',
  'combination':'На BIR нет объекта с такой комбинацией параметров',
  'review':'Нужна ручная проверка сопоставления',
}

CARD_TITLES={
  'year':'НЕ СОВПАДАЕТ ГОД СДАЧИ',
  'price':'НЕ СОВПАДАЕТ ЦЕНА',
  'area':'НЕ СОВПАДАЕТ ПЛОЩАДЬ',
  'rooms':'НЕ СОВПАДАЕТ КОЛИЧЕСТВО КОМНАТ',
  'floor':'НЕ СОВПАДАЕТ ЭТАЖ',
  'address':'НЕ СОВПАДАЕТ АДРЕС',
  'existence':'ОБЪЕКТА НЕТ НА BIR',
  'combination':'НЕТ СОВПАДЕНИЯ КОМНАТ + ПЛОЩАДИ + СПЕЦЦЕНЫ',
  'review':'НУЖНА РУЧНАЯ ПРОВЕРКА',
}

FIELD_LABELS={
  'year':'Год сдачи',
  'price':'Цена',
  'area':'Площадь',
  'rooms':'Комнаты',
  'floor':'Этаж',
  'address':'Адрес',
  'existence':'Нет на BIR',
  'combination':'Нет полной тройки',
  'review':'Нужна проверка',
}

FIELD_ICONS={
  'year':'📅',
  'price':'💶',
  'area':'📐',
  'rooms':'🚪',
  'floor':'🏢',
  'address':'📍',
  'existence':'❌',
  'combination':'🔴',
  'review':'🟡',
}

HOUSE_NAMES={
  'atlantik':'Атлантик',
  'dom-atlantik':'Атлантик',
  'dom-everest':'Эверест',
  'dom-kontinental':'Континенталь',
  'dom-mediteranian':'Медитераниан',
  'dom-shtadt-park':'Штадт-парк',
  'kaspian':'Каспиан', 'dom-kaspian':'Каспиан',
  'lira':'Лира', 'dom-lira':'Лира',
  'orion':'Орион', 'dom-orion':'Орион',
  'andromeda':'Андромеда', 'dom-andromeda':'Андромеда',
  'sirius':'Сириус', 'dom-sirius':'Сириус',
  'vega':'Вега', 'dom-vega':'Вега',
  'kalemegdan':'Калемегдан', 'dom-kalemegdan':'Калемегдан',
  'sad-ermitazh':'Сад Эрмитаж', 'dom-sad-ermitazh':'Сад Эрмитаж',
}

FRESH_SCOPE_STATE='fresh_scope_v4_daily_relevant_only'
PENDING_AUDITS_STATE='pending_audits_v1'
STRICT_ADDRESS_RECHECK_STATE='strict_address_v3_recheck_done'
STRICT_BACKFILL_CLEANUP_STATE='strict_address_v2_cleanup_done'
STRICT_BACKFILL_CUTOFF='2026-09-24T13:05:00+00:00'
RELIABLE_VERSIONS_CUTOFF='2026-09-24T13:01:00+00:00'
AUDIT_POLICY_RECHECK_STATE='strict_tuple_policy_v1_recheck_done'
BIR_CURRENT_SPECIAL_PRICE_STATE='bir_current_listing_special_price_v1_rebuilt'
REAPPEARED_FALSE_ALERT_CLEANUP_STATE='reappeared_false_alert_cleanup_v1'
AUDIT_BATCH_LIMIT=200
ACTIONABLE_FIELDS={'price','area','rooms','year','existence','combination'}
SERVICE_FIELDS=('address','floor','review')

PROFILE_LABELS={p['id']:p['label'] for p in KUFAR_PROFILES}

def profile_label(profile_id):
    return PROFILE_LABELS.get(str(profile_id),f'Профиль {profile_id}')

def fmt_num(v, decimals=2):
    if v is None: return '—'
    try:
        n=float(v)
        s=f'{n:,.{decimals}f}'.replace(',',' ').replace('.',',')
        return s.rstrip('0').rstrip(',')
    except: return str(v)

def fmt_area(v):
    if v is None: return '—'
    try: return f"{float(v):.2f}".replace('.',',')
    except: return str(v)

def fmt_eur(v):
    if v is None: return '—'
    try: return f"{float(v):,.0f}".replace(',',' ')+' €'
    except: return str(v)

def fmt_rooms(v):
    try: return str(int(float(v)))
    except: return str(v) if v is not None else '—'

def parse_any_ts(v):
    if v is None or v=='': return None
    try:
        if isinstance(v,(int,float)) or str(v).strip().isdigit():
            n=float(v)
            if n>10_000_000_000: n/=1000.0
            return datetime.fromtimestamp(n,tz=timezone.utc)
        dt=datetime.fromisoformat(str(v).strip().replace('Z','+00:00'))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    except:
        return None

def fmt_dt_minsk(v):
    dt=parse_any_ts(v)
    return dt.astimezone(MINSK).strftime('%d.%m.%Y, %H:%M') if dt else None

def fmt_short_dt_minsk(v):
    dt=parse_any_ts(v)
    return dt.astimezone(MINSK).strftime('%d.%m %H:%M') if dt else None

def _json_dict(v):
    if isinstance(v,dict): return v
    try:
        out=json.loads(v or '{}')
        return out if isinstance(out,dict) else {}
    except: return {}

def bir_raw_from_row(row):
    return _json_dict(row.get('bir_raw_json') or row.get('raw_json'))

def kufar_raw_from_row(row):
    return _json_dict(row.get('kufar_raw_json'))

def kufar_card_time(raw):
    return fmt_dt_minsk((raw or {}).get('list_time'))

def _version_source_price(row):
    raw=_json_dict((row or {}).get('raw_json'))
    currency=str(raw.get('currency') or '').upper()
    if currency:
        for price in raw.get('calculator') or []:
            if str(price.get('currency') or '').upper()!=currency:
                continue
            try:
                return currency,float(price.get('price'))/100.0
            except (TypeError,ValueError):
                break
    return None

def _fmt_source_price(value):
    if not value:
        return '—'
    currency,amount=value
    try:
        number=f"{float(amount):,.0f}".replace(',',' ')
    except (TypeError,ValueError):
        number=str(amount)
    suffix={'EUR':' €','USD':' $','BYN':' BYN','RUB':' ₽'}.get(str(currency).upper(),' '+str(currency))
    return number+suffix

def _history_value_changed(a,b):
    if a is None or b is None:
        return a is not b
    try:
        return float(a)!=float(b)
    except (TypeError,ValueError):
        return str(a)!=str(b)

def backdated_change_lines(db,event,k):
    """Describe a material edit made to an older Kufar card without changing its publication date."""
    detected=parse_any_ts((event or {}).get('occurred_at'))
    list_time=parse_any_ts((k.raw or {}).get('list_time'))
    if not detected or not list_time or detected-list_time<timedelta(hours=24):
        return []

    rows=db.query(
      """SELECT observed_at,price_eur,area,rooms,floor,address,raw_json
         FROM kufar_versions
         WHERE ad_id=? AND observed_at<=?
         ORDER BY observed_at DESC LIMIT 2""",
      [str(k.ad_id),(event or {}).get('occurred_at')]
    )
    if len(rows)<2:
        return []

    current,previous=rows[0],rows[1]
    changes=[]
    core_changed=False

    current_source=_version_source_price(current)
    previous_source=_version_source_price(previous)
    if current_source and previous_source:
        price_changed=current_source!=previous_source
    else:
        price_changed=_history_value_changed(previous.get('price_eur'),current.get('price_eur'))
    if price_changed:
        core_changed=True
        before=_fmt_source_price(previous_source) if previous_source else fmt_eur(previous.get('price_eur'))
        after=_fmt_source_price(current_source) if current_source else fmt_eur(current.get('price_eur'))
        changes.append(f"цена {before} → {after}")

    if _history_value_changed(previous.get('area'),current.get('area')):
        core_changed=True
        changes.append(f"площадь {fmt_area(previous.get('area'))} → {fmt_area(current.get('area'))} м²")
    if _history_value_changed(previous.get('rooms'),current.get('rooms')):
        core_changed=True
        changes.append(f"комнаты {fmt_rooms(previous.get('rooms'))} → {fmt_rooms(current.get('rooms'))}")

    context_changes=[]
    if _history_value_changed(previous.get('floor'),current.get('floor')):
        context_changes.append(f"этаж {fmt_rooms(previous.get('floor'))} → {fmt_rooms(current.get('floor'))}")
    if _history_value_changed(previous.get('address'),current.get('address')):
        context_changes.append(
          f"адрес {previous.get('address') or '—'} → {current.get('address') or '—'}"
        )

    if not core_changed:
        return []

    changes += context_changes
    return [
      '⚠️ **ЗАДНИМ ЧИСЛОМ ИЗМЕНЕНЫ СУЩЕСТВЕННЫЕ ПАРАМЕТРЫ ОБЪЯВЛЕНИЯ**',
      'Изменено: '+' · '.join(changes),
    ]

def telegram_html(text):
    escaped=html.escape(str(text),quote=False)
    return re.sub(r'\*\*(.+?)\*\*',r'<b>\1</b>',escaped)

def bot_action(text):
    value=(text or '').strip()
    if value.startswith('/invite'): return 'invite'
    if value.startswith('/start'): return 'start'
    if value.startswith('/check') or value==CHECK_BUTTON: return 'check'
    if value.startswith('/review') or value==AMBIGUOUS_BUTTON: return 'review'
    if value.startswith('/state') or value.startswith('/violations') or value in {CURRENT_BUTTON,'📋 Показать расхождения'}: return 'state'
    return None

def start_payload(text):
    match=re.match(r'^/start(?:@\w+)?(?:\s+([A-Za-z0-9_-]{1,64}))?\s*$',(text or '').strip())
    return match.group(1) if match else None

def subscribed_chat_ids(db):
    values=[]
    legacy=db.get_state('telegram_chat_id')
    if legacy: values.append(str(legacy))
    try:
        stored=json.loads(db.get_state(SUBSCRIBERS_STATE,'[]') or '[]')
        if isinstance(stored,list): values += [str(v) for v in stored if v is not None]
    except: pass
    return list(dict.fromkeys(values))

def automatic_chat_ids(db):
    """Send automatic alerts to every connected Telegram subscriber."""
    return subscribed_chat_ids(db)

def add_subscriber(db,chat_id):
    chat_id=str(chat_id)
    values=subscribed_chat_ids(db)
    if chat_id not in values:
        values.append(chat_id)
        db.set_state(SUBSCRIBERS_STATE,json.dumps(values,separators=(',',':')))
    return values

def ensure_control_panel(db,tg,chat_id,*,now=None):
    """Keep an always-available pinned fallback for the main radar action.

    Telegram clients can hide a reply keyboard locally even when is_persistent=True.
    The pinned inline button is therefore the durable control surface: every run
    re-pins the stored panel, and recreates it automatically if the message was
    deleted or can no longer be pinned.
    """
    chat_id=str(chat_id)
    state_key=f'{CONTROL_PANEL_STATE_PREFIX}{chat_id}'
    message_id=db.get_state(state_key,'')
    if message_id and tg.pin(chat_id,message_id):
        return True

    # Automatic panel restoration must not wake subscribers at night.
    local_now = (now or datetime.now(MINSK)).astimezone(MINSK)
    if not 8 <= local_now.hour < 22:
        return False

    try:
        response=tg.send(
          chat_id,
          '📌 Панель радара\n\n'
          'Кнопка ниже всегда показывает все незакрытые нарушения, '
          'даже если сейчас их 0.',
          keyboard=[[{'text':CURRENT_BUTTON,'callback_data':'state_now'}]]
        )
        message_id=((response or {}).get('result') or {}).get('message_id')
        if not message_id:
            return False
        db.set_state(state_key,str(message_id))
        return tg.pin(chat_id,message_id)
    except Exception as exc:
        print(f'TELEGRAM_CONTROL_PANEL_ERROR chat={chat_id} type={type(exc).__name__} detail={exc}')
        return False

def create_invite(db):
    token=secrets.token_urlsafe(24)
    db.set_state(INVITE_TOKEN_STATE,token)
    return f'https://t.me/{BOT_USERNAME}?start={token}'

def consume_invite(db,chat_id,payload):
    expected=db.get_state(INVITE_TOKEN_STATE,'')
    if not payload or not expected or not secrets.compare_digest(str(payload),str(expected)):
        return False
    add_subscriber(db,chat_id)
    db.set_state(INVITE_TOKEN_STATE,'')
    return True

def send_invite(db,tg,owner_chat):
    url=create_invite(db)
    tg.send(
      owner_chat,
      '👭 Ссылка для подключения сестры\n\n'
      'Перешлите ей эту ссылку. Она нажмёт «Старт» и получит кнопки '
      '«📋 Актуальные нарушения» и «🔄 Проверить сейчас». '
      'После подключения автоматические уведомления о новых нарушениях будут приходить и ей.\n\n'
      f'{url}\n\nСсылка одноразовая: посторонний человек подключиться по ней не сможет после её использования.'
    )
    return url

def bir_link_from_row(b):
    raw=bir_raw_from_row(b)
    href=raw.get('house_href')
    if href:
        return urljoin('https://bir.by/',str(href))
    return settings.bir_search_url

def house_label(b):
    raw=bir_raw_from_row(b)
    href=str(raw.get('house_href') or '')
    slug=urlparse(href).path.rstrip('/').split('/')[-1].lower()
    name=HOUSE_NAMES.get(slug)
    number=b.get('building_name')
    if name and number: return f"{name} ({number})"
    return name or number

def card_house_label(b):
    raw=bir_raw_from_row(b)
    href=str(raw.get('house_href') or '')
    slug=urlparse(href).path.rstrip('/').split('/')[-1].lower()
    name=HOUSE_NAMES.get(slug)
    number=b.get('building_name')
    if number:
        number=re.sub(r'^\s*дом\s+','',str(number),flags=re.IGNORECASE)
    if name and number: return f"{name} · дом {number}"
    return name or (f"Дом {number}" if number else None)

def link_keyboard(kufar_url=None,bir_url=None):
    buttons=[]
    if kufar_url: buttons.append({'text':'Открыть Kufar','url':str(kufar_url)})
    if bir_url: buttons.append({'text':'Открыть BIR','url':str(bir_url)})
    return [buttons] if buttons else None

def object_identity_lines(building,address,unit_no,rooms,area,floor,omit_fields=None):
    omit=set(omit_fields or [])
    parts=[]
    if building: parts.append(f"🏢 **{building}**")
    if address: parts.append(f"📍 {address}")
    specs=[]
    if unit_no: specs.append(f"Помещение № {unit_no}")
    if rooms is not None and 'rooms' not in omit: specs.append(f"{fmt_rooms(rooms)}-комн.")
    if area is not None and 'area' not in omit: specs.append(f"{fmt_area(area)} м²")
    if floor is not None and 'floor' not in omit: specs.append(f"{fmt_rooms(floor)} этаж")
    if specs: parts.append("🚪 "+" · ".join(specs))
    return parts

def comparison_lines(row,include_label=False):
    field=row.get('field_name')
    parts=[]
    if include_label:
        parts.append(f"{FIELD_ICONS.get(field,'⚠️')} **{FIELD_LABELS.get(field,field).upper()}**")
    if field=='price':
        try: bir=json.loads(row.get('bir_value') or '{}')
        except: bir={}
        parts += [
          f"**Kufar: {fmt_eur(row.get('new_value'))}**",
          f"**BIR: {fmt_eur(bir.get('regular'))}**",
        ]
        if bir.get('fast') is not None and fmt_eur(bir.get('fast'))!=fmt_eur(bir.get('regular')):
            parts.append(f"**Спеццена BIR: {fmt_eur(bir.get('fast'))}**")
    elif field=='area':
        parts += [f"**Kufar: {fmt_area(row.get('new_value'))} м²**",f"**BIR: {fmt_area(row.get('bir_value'))} м²**"]
    elif field=='rooms':
        parts += [f"**Kufar: {fmt_rooms(row.get('new_value'))} комн.**",f"**BIR: {fmt_rooms(row.get('bir_value'))} комн.**"]
    elif field=='floor':
        parts += [f"**Kufar: {fmt_rooms(row.get('new_value'))} этаж**",f"**BIR: {fmt_rooms(row.get('bir_value'))} этаж**"]
    elif field in ('year','address'):
        parts += [f"**Kufar: {row.get('new_value') or '—'}**",f"**BIR: {row.get('bir_value') or '—'}**"]
    elif field=='existence':
        parts += ["**Kufar: объявление активно**","**BIR: объект не найден**"]
    elif field=='combination':
        try: combo=json.loads(row.get('new_value') or '{}')
        except: combo={}
        price=fmt_eur(combo.get('price')) if isinstance(combo,dict) else '—'
        area=(fmt_area(combo.get('area'))+' м²') if isinstance(combo,dict) and combo.get('area') is not None else '—'
        rooms=(fmt_rooms(combo.get('rooms'))+' комн.') if isinstance(combo,dict) and combo.get('rooms') is not None else '—'
        parts += [
          f"**Kufar: {rooms} · {area} · {price}**",
          "**BIR: нет одного текущего объекта с одновременным совпадением всех трёх параметров**",
        ]
    elif field=='review':
        parts += ["**Автоматически сопоставить квартиру не удалось**",f"Причина: {row.get('bir_value') or 'недостаточно данных'}"]
    return parts

def probable_event(row):
    return row.get('event_type')=='PROBABLE_MISMATCH'

def display_card_title(field,probable=False):
    title=CARD_TITLES.get(field,'НАЙДЕНО РАСХОЖДЕНИЕ')
    return f'ВЕРОЯТНО: {title}' if probable else title

def event_context(db,e,k):
    b={}
    key=e.get('object_key')
    if key:
        rows=db.query('SELECT * FROM bir_objects WHERE object_key=? LIMIT 1',[key])
        if rows: b=rows[0]
    raw={}
    try: raw=json.loads(b.get('raw_json') or '{}')
    except: pass
    building=house_label(b) or raw.get('house_name') or raw.get('building')
    address=k.address or b.get('official_address') or raw.get('address')
    return b,building,address

def fmt_event_group(db,events,k):
    first=events[0]
    b,building,address=event_context(db,first,k)
    fields={e['field_name']:e for e in events}

    all_probable=bool(events) and all(probable_event(event) for event in events)
    marker='🟡' if set(fields)=={'review'} else ('🟠' if all_probable else '🔴')
    if len(fields)==1:
        field=next(iter(fields))
        parts=[f"{marker} **{display_card_title(field,all_probable)}**"]
    else:
        parts=[f"{marker} **{'ВЕРОЯТНЫЕ РАСХОЖДЕНИЯ' if all_probable else 'НЕСКОЛЬКО РАСХОЖДЕНИЙ'}**"]

    warning=backdated_change_lines(db,first,k)
    if warning:
        parts += ['',*warning]

    parts += ['',f"👤 **{profile_label(k.profile_id)}**"]
    parts += object_identity_lines(
      card_house_label(b) or building,address,b.get('unit_no'),
      k.rooms,k.area,k.floor,omit_fields=set(fields)
    )

    for field in ['price','area','rooms','year','combination','existence','floor','address','review']:
        e=fields.get(field)
        if not e: continue
        parts.append('')
        parts += comparison_lines(e,include_label=len(fields)>1)
        if field=='existence':
            if k.price_eur is not None:
                parts.append(f'**Цена Kufar: {fmt_eur(k.price_eur)}**')
            elif k.price_byn is not None:
                parts.append(f'**Цена Kufar: {k.price_byn} BYN**')

    kufar_time=fmt_short_dt_minsk((k.raw or {}).get('list_time'))
    detected_time=fmt_short_dt_minsk(first.get('occurred_at'))
    bir_checked_time=fmt_short_dt_minsk(db.get_state('last_bir_success'))
    times=[]
    if kufar_time: times.append(f"Kufar {kufar_time}")
    if detected_time: times.append(f"радар {detected_time}")
    if bir_checked_time: times.append(f"BIR {bir_checked_time}")
    if times: parts += ['',"🕒 "+" · ".join(times)]
    return '\n'.join(parts)

def event_link_keyboard(db,event,k):
    b,_,_=event_context(db,event,k)
    bir_url=bir_link_from_row(b) if b else settings.bir_search_url
    return link_keyboard(k.url,bir_url)

def compact_comparison(row):
    field=row.get('field_name')
    if field=='price':
        try: bir=json.loads(row.get('bir_value') or '{}')
        except: bir={}
        return f"{fmt_eur(row.get('new_value'))} → {fmt_eur(bir.get('regular') or bir.get('fast'))}"
    if field=='area': return f"{fmt_area(row.get('new_value'))} → {fmt_area(row.get('bir_value'))} м²"
    if field=='rooms': return f"{fmt_rooms(row.get('new_value'))} → {fmt_rooms(row.get('bir_value'))} комн."
    if field=='year': return f"{row.get('new_value')} → {row.get('bir_value')} г."
    if field=='floor': return f"{fmt_rooms(row.get('new_value'))} → {fmt_rooms(row.get('bir_value'))} этаж"
    if field=='address': return f"{row.get('new_value') or '—'} → {row.get('bir_value') or '—'}"
    if field=='existence': return 'активно → объекта нет на BIR'
    if field=='combination':
        try: combo=json.loads(row.get('new_value') or '{}')
        except: combo={}
        if isinstance(combo,dict):
            return f"{fmt_rooms(combo.get('rooms'))} комн. · {fmt_area(combo.get('area'))} м² · {fmt_eur(combo.get('price'))} → полной тройки на BIR нет"
        return 'полной тройки на BIR нет'
    return str(row.get('bir_value') or 'нужна проверка')

def fmt_mass_event_group(field,profile_id,records):
    all_probable=bool(records) and all(probable_event(row) for row,_ in records)
    marker='🟡' if field=='review' else ('🟠' if all_probable else '🔴')
    parts=[
      f"{marker} **{display_card_title(field,all_probable)} — {len(records)}**",'',
      f"👤 **{profile_label(profile_id)}**",
      'Однотипные изменения собраны в одно уведомление:',
    ]
    for row,k in records[:12]:
        parts.append(f"• № {k.ad_id}: {compact_comparison(row)}")
        if k.url: parts.append(str(k.url))
    if len(records)>12:
        parts.append(f"…и ещё {len(records)-12}. Полный список доступен по кнопке проверки.")
    return '\n'.join(parts)

def split_mass_records(records,min_size=5):
    grouped={}
    for row,k in records:
        key=(str(k.profile_id),row.get('field_name'))
        grouped.setdefault(key,[]).append((row,k))
    mass=[]; singles=[]
    for (profile_id,field),group in grouped.items():
        if len(group)>=min_size:
            mass.append((field,profile_id,group))
        else:
            singles.extend(group)
    return mass,singles

def actionable_event_records(records):
    return [
      (event,item) for event,item in records
      if event.get('field_name') in ACTIONABLE_FIELDS
    ]

def notifiable_new_events(new_events, prior_active, kufar_changed):
    """Do not announce BIR-only reclassification of an unresolved violation again.

    A genuinely edited Kufar card and a newly violating card still notify.
    Event history and the current unresolved list are intentionally untouched.
    """
    if not kufar_changed and any(field in ACTIONABLE_FIELDS for field in (prior_active or {})):
        return []
    return new_events

def save_diag(db,source,diag):
    ts=datetime.now(timezone.utc).isoformat(); stm=[]; seen=set()
    for row in diag[-10:]:
        url=row[0] if len(row)>0 else None
        method=row[1] if len(row)>1 else None
        status=row[2] if len(row)>2 else None
        ct=row[3] if len(row)>3 else None
        note=' | '.join(str(x) for x in row[4:]) if len(row)>4 else None
        key=(url,method,status,ct,note)
        if key in seen: continue
        seen.add(key)
        stm.append(('INSERT INTO source_diagnostics(source,observed_at,url,method,status,content_type,note) VALUES(?,?,?,?,?,?,?)',[source,ts,url,method,status,ct,note]))
    for i in range(0,len(stm),75): db.batch(stm[i:i+75])

def parse_ts(v):
    try: return datetime.fromisoformat(v.replace('Z','+00:00'))
    except: return None

async def collect_bir(db,force=False):
    source=history_db()
    last=db.get_state('last_bir_success')
    # The first deployment of the current-listing price source must rebuild the
    # operational BIR snapshot even when the upstream scan timestamp is unchanged.
    # Without this one-time migration the old detail-card prices survive in D1.
    price_source_ready=db.get_state(BIR_CURRENT_SPECIAL_PRICE_STATE,'')=='1'
    reusable=last if not force and price_source_ready and last else None
    if reusable:
        items,checked_at=load_bir_snapshot(source,skip_checked_at=reusable)
    else:
        items,checked_at=load_bir_snapshot(source)
    if not force and price_source_ready and last and checked_at and str(last)==str(checked_at):
        return False
    if items is None:
        raise RuntimeError('BIR snapshot was unexpectedly skipped')
    save_bir(db,items)
    db.set_state('last_bir_success',str(checked_at or datetime.now(timezone.utc).isoformat()))
    db.set_state('last_bir_count',str(len(items)))
    db.set_state('last_bir_source','bir-history-residential')
    db.set_state(BIR_CURRENT_SPECIAL_PRICE_STATE,'1')
    # Reuse this already-loaded snapshot. An export failure must not stop
    # Kufar; the existing independent verified Bir export remains available.
    if os.getenv('RADAR_SHARED_BIR_EXPORT')=='1':
        try:
            result=publish_shared_bir(items,checked_at,os.getenv('GITHUB_TOKEN'))
            print(f'BIR_SHARED_EXPORT {result} checked_at={checked_at} items={len(items)}')
        except Exception as exc:
            print(f'::warning::BIR_SHARED_EXPORT_FAILED type={type(exc).__name__}')
    return True

async def collect_kufar(db,profile):
    profile_id=profile['id']
    source=history_db()
    try:
        items,state=load_kufar_profile_snapshot(source,profile_id)
    except RuntimeError as exc:
        # No legacy network fallback: keep the last known local snapshot until the
        # new bridge has completed at least one trustworthy full cycle.
        items=current_kufar(db,profile_id)
        print(f'KUFAR_BRIDGE_PENDING profile={profile_id} detail={exc}')
        return [],[],len(items)
    try:
        changed,previous_active=save_kufar(db,items,profile_id,return_previous_count=True)
    except InvalidKufarSnapshot as exc:
        # Preserve the working snapshot and its freshness. Returning no items
        # also excludes this profile from fresh and pending audits this run.
        print(f'::warning::KUFAR_SNAPSHOT_REJECTED profile={profile_id}: {exc}; profile audit skipped')
        rows=db.query('SELECT COUNT(*) AS n FROM kufar_ads WHERE active=1 AND profile_id=?',[profile_id])
        return [],[],int(rows[0]['n']) if rows else 0
    checked_at=state.get('last_success_at') or datetime.now(timezone.utc).isoformat()
    db.set_state('last_kufar_success',str(checked_at))
    db.set_state(f'last_kufar_count:{profile_id}',str(len(items)))
    db.set_state(f'last_kufar_source:{profile_id}','kufar-bir-bridge')
    return items,changed,previous_active

def listing_is_today(item,local_now=None):
    """Kufar list_time dated today means a fresh listing or a listing raised today."""
    local_now=local_now or datetime.now(MINSK)
    dt=parse_any_ts((item.raw or {}).get('list_time'))
    return bool(dt and dt.astimezone(MINSK).date()==local_now.astimezone(MINSK).date())

def today_start_utc(local_now=None):
    local_now=local_now or datetime.now(MINSK)
    midnight=datetime.combine(local_now.date(),datetime.min.time(),tzinfo=MINSK)
    return midnight.astimezone(timezone.utc).isoformat()

def choose_audit_targets(items,changed,previous_active,audit_today_on_baseline=False,local_now=None):
    total=len(items)
    if not total: return [],'empty_snapshot'
    if previous_active<max(20,int(total*0.50)):
        if audit_today_on_baseline:
            fresh=[item for item in changed if listing_is_today(item,local_now)]
            return fresh,'baseline_today_only'
        return [],'baseline_only'
    if len(changed)>max(25,int(total*0.10)):
        return changed,'bulk_incremental'
    return changed,'incremental'

def is_commercial_listing(item):
    """Exclude Kufar commercial category 1050 from residential BIR audits."""
    raw=item.raw or {}
    if str(raw.get('category'))=='1050':
        return True
    return any(p.get('p')=='category' and str(p.get('v'))=='1050'
               for p in (raw.get('ad_parameters') or []) if isinstance(p,dict))

def include_active_event_targets(items,targets,active_ad_ids):
    """Include selected current ads without duplicating already selected targets."""
    out=list(targets); seen={item.ad_id for item in out}
    wanted={str(ad_id) for ad_id in active_ad_ids}
    for item in items:
        if item.ad_id in wanted and item.ad_id not in seen:
            out.append(item); seen.add(item.ad_id)
    return out

def load_pending_audits(db):
    try:
        value=json.loads(db.get_state(PENDING_AUDITS_STATE,'{}') or '{}')
        return value if isinstance(value,dict) else {}
    except (TypeError,ValueError):
        return {}

def save_pending_audits(db,pending):
    db.set_state(PENDING_AUDITS_STATE,json.dumps(pending,ensure_ascii=False,separators=(',',':')))

def enqueue_pending_audits(pending,items,reason='new_or_changed'):
    ts=datetime.now(timezone.utc).isoformat()
    for item in items:
        old=pending.get(item.ad_id) or {}
        pending[item.ad_id]={
          'profile_id':str(item.profile_id),'reason':reason,
          'first_queued_at':old.get('first_queued_at') or ts,
          'last_queued_at':ts,'attempts':int(old.get('attempts') or 0),
        }
    return pending

def reliable_today_version_ad_ids(db,local_now=None):
    local_now=local_now or datetime.now(MINSK)
    midnight=datetime.combine(
      local_now.date(),datetime.min.time(),tzinfo=MINSK
    ).astimezone(timezone.utc).isoformat()
    start=max(midnight,RELIABLE_VERSIONS_CUTOFF)
    rows=db.query('SELECT DISTINCT ad_id FROM kufar_versions WHERE observed_at>=?',[start])
    return {str(row['ad_id']) for row in rows}

def cleanup_polluted_strict_backfill(db,pending):
    """Undo v1 backfill fed by legacy FX-noisy versions; fresh cards are re-audited below."""
    if db.get_state(STRICT_BACKFILL_CLEANUP_STATE,'')=='1':
        return 0
    polluted={ad_id for ad_id,row in pending.items() if row.get('reason')=='strict_address_recheck'}
    for ad_id in polluted:
        pending.pop(ad_id,None)
    ts=datetime.now(timezone.utc).isoformat()
    db.execute(
      'UPDATE events SET active=0,resolved_at=? WHERE active=1 AND occurred_at>=?',
      [ts,STRICT_BACKFILL_CUTOFF]
    )
    db.set_state(STRICT_BACKFILL_CLEANUP_STATE,'1')
    return len(polluted)

def cleanup_reappeared_false_alerts_once(db):
    """Close the three 03.10 alerts proven to come from snapshot disappearance/reappearance."""
    if db.get_state(REAPPEARED_FALSE_ALERT_CLEANUP_STATE,'')=='1':
        return 0
    ad_ids=('1076366452','1076366808','1076366896')
    placeholders=','.join('?' for _ in ad_ids)
    rows=db.query(
      f'''SELECT id FROM events
          WHERE active=1
            AND field_name='combination'
            AND ad_id IN ({placeholders})
            AND occurred_at>='2026-10-03T16:53:00+00:00'
            AND occurred_at<'2026-10-03T16:54:30+00:00' ''',
      list(ad_ids)
    )
    ids=[row['id'] for row in rows]
    ts=datetime.now(timezone.utc).isoformat()
    statements=[
      ('UPDATE events SET active=0,resolved_at=? WHERE id=?',[ts,event_id])
      for event_id in ids
    ]
    statements.append((
      'INSERT INTO state(key,value,updated_at) VALUES(?,?,?) '
      'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',
      [REAPPEARED_FALSE_ALERT_CLEANUP_STATE,'1',ts]
    ))
    db.batch(statements)
    return len(ids)

def archive_legacy_events_once(db):
    if db.get_state(FRESH_SCOPE_STATE,'')=='1': return 0
    rows=db.query('SELECT COUNT(*) AS n FROM events WHERE active=1')
    count=int(rows[0]['n']) if rows else 0
    ts=datetime.now(timezone.utc).isoformat()
    db.batch([
      ('UPDATE events SET active=0,resolved_at=? WHERE active=1',[ts]),
      ('INSERT INTO state(key,value,updated_at) VALUES(?,?,?) '
       'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',
       [FRESH_SCOPE_STATE,'1',ts]),
      ('INSERT INTO state(key,value,updated_at) VALUES(?,?,?) '
       'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',
       ['fresh_scope_v3_cutover_at',ts,ts]),
      ('INSERT INTO state(key,value,updated_at) VALUES(?,?,?) '
       'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',
       ['fresh_scope_v3_archived_events',str(count),ts]),
    ])
    return count

def close_inactive_ad_events(db):
    ts=datetime.now(timezone.utc).isoformat()
    db.execute(
      'UPDATE events SET active=0,resolved_at=? WHERE active=1 AND occurred_at>=? '
      'AND EXISTS (SELECT 1 FROM kufar_ads k WHERE k.ad_id=events.ad_id AND k.active=0)',
      [ts,settings.live_cutoff_utc]
    )

def close_rounded_area_events(db):
    rows=db.query(
      '''SELECT e.id, k.area AS kufar_area, b.area AS bir_area
         FROM events e
         JOIN kufar_ads k ON k.ad_id=e.ad_id
         JOIN bir_objects b ON b.object_key=e.object_key
         WHERE e.active=1 AND e.field_name='area' AND e.occurred_at>=?''',
      [settings.live_cutoff_utc]
    )
    ids=[r['id'] for r in rows if area_close(r.get('kufar_area'),r.get('bir_area'))]
    ts=datetime.now(timezone.utc).isoformat()
    for i in range(0,len(ids),75):
        db.batch([('UPDATE events SET active=0,resolved_at=? WHERE id=?',[ts,event_id]) for event_id in ids[i:i+75]])
    return len(ids)

def active_event_count(db):
    rows=db.query('SELECT COUNT(*) AS n FROM events WHERE active=1 AND occurred_at>=?',[settings.live_cutoff_utc])
    return int(rows[0]['n']) if rows else 0

def active_event_counts(db):
    rows=db.query(
      'SELECT field_name, COUNT(*) AS n FROM events '
      'WHERE active=1 AND occurred_at>=? GROUP BY field_name ORDER BY field_name',
      [settings.live_cutoff_utc]
    )
    return {r['field_name']: int(r['n']) for r in rows}

def active_event_type_counts(db):
    rows=db.query(
      'SELECT event_type, COUNT(*) AS n FROM events '
      'WHERE active=1 AND occurred_at>=? GROUP BY event_type ORDER BY event_type',
      [settings.live_cutoff_utc]
    )
    return {r['event_type']:int(r['n']) for r in rows}

def active_event_breakdown(db):
    """Calculate both existing summaries from a single consistent D1 scan."""
    rows=db.query(
      'SELECT field_name,event_type,COUNT(*) AS n FROM events '
      'WHERE active=1 AND occurred_at>=? GROUP BY field_name,event_type',
      [settings.live_cutoff_utc]
    )
    by_field={}
    by_type={}
    for row in rows:
        n=int(row['n'])
        field=row['field_name']
        kind=row['event_type']
        by_field[field]=by_field.get(field,0)+n
        by_type[kind]=by_type.get(kind,0)+n
    return dict(sorted(by_field.items())),dict(sorted(by_type.items()))


def process_updates(db,tg):
    offset=int(db.get_state('telegram_offset','0') or 0)
    initial_offset=offset
    force_chats=set(); show_chats=set(); review_chats=set(); joined_chats=set()
    try:
        ups=tg.get_updates(offset)
    except Exception as exc:
        print(f'TELEGRAM_POLL_ERROR type={type(exc).__name__}')
        return force_chats,show_chats,review_chats,joined_chats
    for u in ups:
        offset=max(offset,int(u['update_id'])+1)
        if 'message' in u:
            m=u['message']; cid=str(m['chat']['id']); txt=m.get('text','')
            action=bot_action(txt)
            owner=db.get_state('telegram_chat_id')
            if not owner and action=='start' and m['chat'].get('type')=='private':
                db.set_state('telegram_chat_id',cid)
                add_subscriber(db,cid)
                owner=cid
            allowed=set(subscribed_chat_ids(db))

            if cid not in allowed:
                if action=='start' and m['chat'].get('type')=='private' and consume_invite(db,cid,start_payload(txt)):
                    joined_chats.add(cid)
                    tg.send(
                      cid,
                      'Радар подключён. Новые нарушения будут приходить автоматически. '
                      'Кнопка «📋 Актуальные нарушения» показывает все незакрытые случаи.',
                      reply_keyboard=MAIN_KEYBOARD
                    )
                elif action=='start':
                    safe_send(tg,cid,'Этот радар закрытый. Для подключения нужна действующая пригласительная ссылка.')
                continue

            if action=='start':
                tg.send(
                  cid,
                  'Радар подключён. Новые нарушения будут приходить автоматически. '
                  'Кнопка «📋 Актуальные нарушения» показывает все незакрытые случаи, '
                  'включая нарушения из предыдущих дней.',
                  reply_keyboard=MAIN_KEYBOARD
                )
                db.set_state(KEYBOARD_STATE,'1')
            elif action=='check':
                force_chats.add(cid)
            elif action=='state':
                show_chats.add(cid)
            elif action=='review':
                review_chats.add(cid)
            elif action=='invite' and cid==str(owner):
                send_invite(db,tg,cid)
        elif 'callback_query' in u:
            q=u['callback_query']; cid=str(q['message']['chat']['id'])
            if cid not in set(subscribed_chat_ids(db)): continue
            tg.answer_callback(q['id'])
            if q.get('data')=='check_now': force_chats.add(cid)
            if q.get('data') in {'state_now','violations'}: show_chats.add(cid)
            if q.get('data')=='review_cases': review_chats.add(cid)
    if offset!=initial_offset:
        db.set_state('telegram_offset',str(offset))
    return force_chats,show_chats,review_chats,joined_chats

def summary_rows(db):
    """All currently unresolved actionable violations, not only today's."""
    return db.query(
      '''SELECT e.*, k.profile_id, k.url, k.address, k.area, k.rooms, k.floor,
                k.raw_json AS kufar_raw_json,
                b.building_name, b.official_address, b.unit_no,
                b.raw_json AS bir_raw_json
         FROM events e
         JOIN kufar_ads k ON k.ad_id=e.ad_id
         LEFT JOIN bir_objects b ON b.object_key=e.object_key
         WHERE e.active=1 AND k.active=1
           AND e.field_name IN ('price','area','rooms','year','existence','combination')
         ORDER BY e.occurred_at DESC'''
    )

def current_violations_messages_html(rows):
    """Compact mobile-friendly current-state list; split when Telegram gets long."""
    if not rows:
        return ['✅ <b>АКТУАЛЬНЫХ НАРУШЕНИЙ НЕТ</b>']

    people={}
    for row in rows:
        pid=str(row.get('profile_id') or '')
        people[pid]=people.get(pid,0)+1
    people_line=' · '.join(
      f"{html.escape(profile_label(pid))}: {count}"
      for pid,count in people.items()
    )

    messages=[]
    header=(
      f"📋 <b>АКТУАЛЬНЫЕ НАРУШЕНИЯ — {len(rows)}</b>\n"
      f"{people_line}\n\n"
      "Показаны только незакрытые нарушения:"
    )
    current=header
    for index,row in enumerate(rows,1):
        field=row.get('field_name')
        icon=FIELD_ICONS.get(field,'⚠️')
        label=FIELD_LABELS.get(field,field)
        when=fmt_short_dt_minsk(row.get('occurred_at')) or '—'
        person=html.escape(profile_label(row.get('profile_id')))
        comparison=html.escape(compact_comparison(row))
        ad_id=html.escape(str(row.get('ad_id') or '—'))
        url=str(row.get('url') or '')
        link=(
          f'<a href="{html.escape(url,quote=True)}">Kufar №{ad_id}</a>'
          if url else f'Kufar №{ad_id}'
        )
        line=(
          f"\n\n{index}. <b>{when}</b> · {person}\n"
          f"{icon} {html.escape(str(label))}: {comparison}\n"
          f"{link}"
        )
        if len(current)+len(line)>3800 and current!=header:
            messages.append(current)
            current=f"📋 <b>АКТУАЛЬНЫЕ НАРУШЕНИЯ — продолжение</b>{line}"
        else:
            current+=line
    messages.append(current)
    return messages

def service_event_counts(db):
    rows=db.query(
      '''SELECT e.field_name,COUNT(*) AS n
         FROM events e
         JOIN kufar_ads k ON k.ad_id=e.ad_id
         WHERE e.active=1 AND k.active=1 AND e.occurred_at>=?
           AND e.field_name NOT IN ('price','area','rooms','year','existence','combination')
         GROUP BY e.field_name ORDER BY e.field_name''',
      [today_start_utc()]
    )
    return {row['field_name']:int(row['n']) for row in rows}

def review_rows(db):
    return db.query(
      '''SELECT e.*, k.profile_id, k.url, k.address, k.area, k.rooms, k.floor,
                b.building_name, b.official_address, b.unit_no,
                b.raw_json AS bir_raw_json
         FROM events e
         JOIN kufar_ads k ON k.ad_id=e.ad_id
         LEFT JOIN bir_objects b ON b.object_key=e.object_key
         WHERE e.active=1 AND k.active=1 AND e.occurred_at>=?
           AND e.field_name='review'
         ORDER BY e.occurred_at DESC''',
      [today_start_utc()]
    )

def compact_review_summary(rows):
    if not rows:
        return '✅ **Неоднозначных случаев нет**'
    parts=[f"⚠️ **НЕОДНОЗНАЧНЫЕ СЛУЧАИ — {len(rows)}**",'']
    for index,row in enumerate(rows,1):
        house=card_house_label(row) or row.get('building_name') or 'дом не определён'
        unit=f"пом. {row.get('unit_no')}" if row.get('unit_no') else 'помещение не определено'
        reason=row.get('bir_value') or row.get('new_value') or 'требуется ручная проверка'
        reason=re.sub(r'\s+',' ',str(reason)).strip()
        parts.append(
          f"{index}. **{profile_label(row.get('profile_id'))}** · {house} · {unit}\n"
          f"   {reason}"
        )
    text='\n'.join(parts)
    if len(text)>3900:
        text=text[:3850].rsplit('\n',1)[0]+'\n\n…список сокращён до лимита Telegram.'
    return text

def compact_review_summary_html(rows):
    if not rows:
        return '<b>✅ Неоднозначных случаев нет</b>'
    parts=[f"⚠️ <b>НЕОДНОЗНАЧНЫЕ СЛУЧАИ — {len(rows)}</b>",'']
    for index,row in enumerate(rows,1):
        house=card_house_label(row) or row.get('building_name') or 'дом не определён'
        unit=f"пом. {row.get('unit_no')}" if row.get('unit_no') else 'помещение не определено'
        reason=row.get('bir_value') or row.get('new_value') or 'требуется ручная проверка'
        reason=re.sub(r'\s+',' ',str(reason)).strip()
        links=[]
        if row.get('url'):
            links.append(f'<a href="{html.escape(str(row["url"]),quote=True)}">Kufar</a>')
        bir_url=bir_link_from_row(row) if row.get('object_key') else settings.bir_search_url
        if bir_url:
            links.append(f'<a href="{html.escape(str(bir_url),quote=True)}">BIR</a>')
        parts.append(
          f"{index}. <b>{html.escape(profile_label(row.get('profile_id')))}</b> · "
          f"{html.escape(str(house))} · {html.escape(str(unit))}\n"
          f"   {html.escape(reason)}\n"
          f"   🔗 {' · '.join(links)}"
        )
    text='\n'.join(parts)
    if len(text)>4000:
        text=text[:3900].rsplit('\n',1)[0]+'\n\n…список сокращён до лимита Telegram.'
    return text

def send_review_summary(db,tg,chat):
    tg.send(chat,compact_review_summary_html(review_rows(db)),parse_mode='HTML')

def summary_card(r,bir_checked_at=None):
    field=r.get('field_name')
    probable=probable_event(r)
    building=card_house_label(r)
    address=r.get('address') or r.get('official_address')
    parts=[
      f"{'🟡' if field=='review' else ('🟠' if probable else '🔴')} **{display_card_title(field,probable)}**",'',
      f"👤 **{profile_label(r.get('profile_id'))}**"
    ]
    parts += object_identity_lines(
      building,address,r.get('unit_no'),r.get('rooms'),r.get('area'),r.get('floor'),
      omit_fields={field}
    )
    parts.append('')
    parts += comparison_lines(r)

    kufar_time=fmt_short_dt_minsk((kufar_raw_from_row(r) or {}).get('list_time'))
    detected_time=fmt_short_dt_minsk(r.get('occurred_at'))
    bir_time=fmt_short_dt_minsk(bir_checked_at)
    times=[]
    if kufar_time: times.append(f"Kufar {kufar_time}")
    if detected_time: times.append(f"радар {detected_time}")
    if bir_time: times.append(f"BIR {bir_time}")
    if times: parts += ['',"🕒 "+" · ".join(times)]
    return '\n'.join(parts)

def summary_line(r,bir_checked_at=None):
    return summary_card(r,bir_checked_at)

def summary_link_keyboard(r):
    bir_url=bir_link_from_row(r) if r.get('object_key') else settings.bir_search_url
    return link_keyboard(r.get('url'),bir_url)

def summary_overview(rows,bir_checked_at=None,mode='status',local_now=None,service_counts=None):
    now=local_now or datetime.now(MINSK)
    service_counts=dict(service_counts or {})
    for row in rows:
        field=row.get('field_name')
        if field not in ACTIONABLE_FIELDS:
            service_counts[field]=service_counts.get(field,0)+1
    rows=[row for row in rows if row.get('field_name') in ACTIONABLE_FIELDS]
    title='☀️ **УТРЕННЯЯ ПРОВЕРКА' if mode=='morning' else '🔎 **ПРОВЕРКА ОБЪЯВЛЕНИЙ'
    parts=[f"{title} — {now.strftime('%d.%m')}**",'']
    if not rows:
        parts.append('✅ **Нарушений цены, площади, комнатности и года сдачи не обнаружено**')
    else:
        parts.append(f"⚠️ **Найдено нарушений: {len(rows)}**")
        counts={}
        for r in rows:
            field=r.get('field_name')
            counts[field]=counts.get(field,0)+1
        parts.append('')
        for field in ['price','area','rooms','year']:
            if counts.get(field):
                parts.append(f"{FIELD_ICONS.get(field,'⚠️')} {FIELD_LABELS.get(field,field)} — {counts[field]}")
        people={}
        for r in rows:
            profile_id=r.get('profile_id')
            if profile_id:
                people[profile_id]=people.get(profile_id,0)+1
        if people:
            parts.append('')
            for profile_id,count in people.items():
                parts.append(f"👤 {profile_label(profile_id)} — {count}")
    service_total=sum(service_counts.values())
    if service_total:
        labels={'address':'адрес','floor':'этаж','rooms':'комнаты','existence':'наличие','review':'сопоставление'}
        details=[
          f"{labels.get(field,field)} {service_counts[field]}"
          for field in SERVICE_FIELDS if service_counts.get(field)
        ]
        parts += [
          '',
          f"ℹ️ **Служебные сигналы — {service_total}** (без отдельных уведомлений)",
          ' · '.join(details),
        ]
    checked=parse_any_ts(bir_checked_at)
    if checked:
        parts += ['',f"Проверка завершена в {checked.astimezone(MINSK).strftime('%H:%M')}"]
    return '\n'.join(parts)

def send_state_summary(db,tg,chat,keyboard=True,mode='status'):
    rows=summary_rows(db)
    messages=current_violations_messages_html(rows)
    for index,message in enumerate(messages):
        tg.send(
          chat,message,parse_mode='HTML',
          reply_keyboard=MAIN_KEYBOARD if keyboard and index==0 else None
        )

def safe_state_summary(db,tg,chat,keyboard=True,mode='status'):
    try:
        send_state_summary(db,tg,chat,keyboard=keyboard,mode=mode)
        return True
    except Exception as exc:
        print(f'TELEGRAM_SEND_ERROR chat={chat} type={type(exc).__name__} detail={exc}')
        return False

def safe_send(tg,chat,text,**kwargs):
    try:
        tg.send(chat,text,**kwargs)
        return True
    except Exception as exc:
        print(f'TELEGRAM_SEND_ERROR chat={chat} type={type(exc).__name__} detail={exc}')
        return False

AUTO_QUEUE_STATE='telegram_auto_notification_queue_v1'

def load_auto_queue(db):
    try:
        value=json.loads(db.get_state(AUTO_QUEUE_STATE,'[]') or '[]')
        return value if isinstance(value,list) else []
    except (TypeError,ValueError):
        return []

def save_auto_queue(db,queue):
    db.set_state(AUTO_QUEUE_STATE,json.dumps(queue,ensure_ascii=False,separators=(',',':')))

def queue_auto_notification(db,queue,chats,text,keyboard=None,parse_mode='HTML',category='violation'):
    # Business alerts reach subscribers; technical notices are owner-only.
    if category not in ('violation', 'technical'):
        raise ValueError(f'Unsupported notification category: {category}')
    owner=db.get_state('telegram_chat_id')
    if category == 'technical':
        chats=[owner] if owner else []
    elif owner:
        # The owner receives technical alerts only; other subscribers
        # continue to receive employee violations and resolutions.
        chats=[chat for chat in chats if str(chat)!=str(owner)]
    # Persist alerts (and original detection text) before attempting Telegram.
    recipients=list(dict.fromkeys(str(chat) for chat in chats if chat is not None))
    if not recipients:
        return
    queue.append({
        'id':secrets.token_hex(12),
        'queued_at':datetime.now(timezone.utc).isoformat(),
        'text':text,
        'keyboard':keyboard,
        'parse_mode':parse_mode,
        'pending_chats':recipients,
        'category':category,
    })
    save_auto_queue(db,queue)

def flush_auto_queue(db,tg,queue,local_now):
    # Minsk quiet hours: 22:00 inclusive until 08:00 exclusive.
    if not 8 <= local_now.hour < 22:
        print(f'TELEGRAM_QUIET_HOURS pending={len(queue)}')
        return 0
    sent=0
    unavailable=set()
    for alert in list(queue):
        remaining=alert.get('pending_chats') or []
        owner=db.get_state('telegram_chat_id')
        if owner:
            # Recheck consent at delivery, including older queued business alerts.
            # Legacy production records came from violation/resolution paths.
            category=alert.get('category','violation')
            permitted=([chat for chat in remaining if str(chat)==str(owner)]
                       if category=='technical' else
                       [chat for chat in remaining if str(chat)!=str(owner)])
            if permitted!=remaining:
                remaining=permitted
                alert['pending_chats']=remaining
                save_auto_queue(db,queue)
        if not remaining:
            queue.remove(alert)
            save_auto_queue(db,queue)
            continue
        for chat in list(remaining):
            if chat in unavailable:
                continue
            # Persist the Telegram API receipt together with the queue acknowledgement.
            # A receipt means Telegram accepted the message, not that it was read.
            db.execute("""CREATE TABLE IF NOT EXISTS telegram_delivery_receipts (
                alert_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id INTEGER NOT NULL,
                queued_at TEXT, sent_at TEXT NOT NULL, category TEXT NOT NULL, text TEXT,
                PRIMARY KEY(alert_id,chat_id))""")
            existing=db.query('SELECT message_id FROM telegram_delivery_receipts WHERE alert_id=? AND chat_id=?',[alert['id'],chat])
            if not existing:
                try:
                    response=tg.send(chat,alert.get('text',''),keyboard=alert.get('keyboard'),
                                     parse_mode=alert.get('parse_mode'))
                    message_id=response['result']['message_id']
                except Exception as exc:
                    print(f'TELEGRAM_SEND_ERROR type={type(exc).__name__}')
                    unavailable.add(chat)
                    continue
                db.execute("""INSERT INTO telegram_delivery_receipts
                    (alert_id,chat_id,message_id,queued_at,sent_at,category,text)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(alert_id,chat_id) DO NOTHING""",
                    [alert['id'],chat,message_id,alert.get('queued_at'),
                     datetime.now(timezone.utc).isoformat(),alert.get('category','violation'),alert.get('text','')])
            remaining.remove(chat)
            alert['pending_chats']=remaining
            sent+=1
            if not alert['pending_chats']:
                queue.remove(alert)
            save_auto_queue(db,queue)
    print(f'TELEGRAM_AUTO_DELIVERY sent={sent} pending={len(queue)}')
    return sent

def resolved_price_notification(db, event, k, observed_at):
    """Report a verified closure, without claiming an edit if the source did not change."""
    old=event.get('new_value')
    new=k.price_eur
    changed=_history_value_changed(old,new)
    b,building,address=event_context(db,event,k)
    parts=[
      '✅ **РАСХОЖДЕНИЕ ПО ЦЕНЕ УСТРАНЕНО**','',
      f"👤 **{profile_label(k.profile_id)}**",
    ]
    parts+=object_identity_lines(
      card_house_label(b) or building,address,b.get('unit_no'),
      k.rooms,k.area,k.floor
    )
    parts+=['']
    if changed:
        parts.append(f"💶 **Kufar: {fmt_eur(old)} → {fmt_eur(new)}**")
    else:
        parts.append(f"💶 **Kufar: {fmt_eur(new)}**")
        parts.append('Расхождение закрылось без зафиксированного изменения цены Kufar.')
    if b.get('price_fast_eur') is not None:
        parts.append(f"**Спеццена BIR: {fmt_eur(b.get('price_fast_eur'))}**")
    parts+=['',f"🕒 Обнаружено исправление: {fmt_short_dt_minsk(observed_at) or '—'}"]
    return telegram_html('\n'.join(parts)),event_link_keyboard(db,event,k)

def should_live_notify(local_now):
    # There is no separate morning digest anymore, so new violations must not
    # disappear merely because they were detected outside the old daytime window.
    return True

def should_send_morning_summary(db,local_now):
    return False

async def run():
    db=D1(); tg=Telegram()
    db.batch([('''UPDATE events SET active=0,resolved_at=?
        WHERE active=1 AND field_name='area'
          AND CAST(new_value AS REAL)=44 AND CAST(bir_value AS REAL)=44.11
          AND EXISTS (SELECT 1 FROM kufar_ads k WHERE k.ad_id=events.ad_id AND k.profile_id='11080367')''',
        [datetime.now(timezone.utc).isoformat()])])
    force_chats,show_chats,review_chats,joined_chats=process_updates(db,tg)
    auto_chats=automatic_chat_ids(db)
    owner=db.get_state('telegram_chat_id')

    # Telegram may hide a persistent reply keyboard client-side. Keep a second,
    # pinned control panel alive independently of violation count or chat cleanup.
    for chat in auto_chats:
        ensure_control_panel(db,tg,chat)
        ensure_navigation(db,tg,chat)

    if owner and 8 <= datetime.now(MINSK).hour < 22 and db.get_state(INVITE_NOTICE_STATE,'')!='1':
        try:
            send_invite(db,tg,str(owner))
            db.set_state(INVITE_NOTICE_STATE,'1')
        except Exception as exc:
            print(f'TELEGRAM_INVITE_ERROR type={type(exc).__name__} detail={exc}')

    bir_changed=await collect_bir(db,force=bool(force_chats))
    pending=load_pending_audits(db)
    cleaned_polluted_pending=cleanup_polluted_strict_backfill(db,pending)
    profile_runs=[]; targets=[]; all_items=[]; current_selected_ids=set()
    kufar_changed_ad_ids=set()
    # Use the same verified, enabled census as the source collector.
    census=history_db().query("SELECT profile_id,contact_names FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id")
    configured={p['id']:p for p in KUFAR_PROFILES}
    profiles=[]
    for row in census:
        pid=str(row['profile_id'])
        profile=configured.get(pid) or {'id':pid,'label':row.get('contact_names') or f'Профиль {pid}','audit_today_on_baseline':True}
        PROFILE_LABELS[pid]=profile['label']
        profiles.append(profile)
    if not profiles:
        raise RuntimeError('No enabled verified Kufar profiles')
    for profile in profiles:
        try:
            items,changed,previous_active=await collect_kufar(db,profile)
        except Exception as exc:
            print(f'::warning::KUFAR_PROFILE_FAILED profile={profile["id"]} type={type(exc).__name__}')
            continue
        kufar_changed_ad_ids.update(item.ad_id for item in changed)
        all_items.extend(items)
        selected,selection_mode=choose_audit_targets(
          items,changed,previous_active,
          audit_today_on_baseline=profile.get('audit_today_on_baseline',False),
          local_now=datetime.now(MINSK)
        )
        enqueue_pending_audits(pending,selected)
        targets.extend(selected)
        current_selected_ids.update(item.ad_id for item in selected)
        profile_runs.append({
          'id':profile['id'],'label':profile['label'],'items':len(items),
          'changed':len(changed),'previous_active':previous_active,
          'targets':len(selected),'mode':selection_mode,
        })
    # Persist before auditing: if the run is interrupted, no detected change is lost.
    save_pending_audits(db,pending)

    targets=include_active_event_targets(all_items,targets,set(pending))

    # Manual "check now" means: re-check only today's fresh/raised listings.
    # Old untouched ads must never be dragged back into the day's audit.
    today_ids={item.ad_id for item in all_items if listing_is_today(item,datetime.now(MINSK))}
    if force_chats:
        today_items=[item for item in all_items if item.ad_id in today_ids]
        enqueue_pending_audits(pending,today_items,reason='manual_today_fresh_or_raised')
        save_pending_audits(db,pending)
        targets=include_active_event_targets(all_items,targets,today_ids)

    scope_reset=db.get_state(FRESH_SCOPE_STATE,'')!='1'
    archived_legacy_events=archive_legacy_events_once(db)
    cleaned_reappeared_false_alerts=cleanup_reappeared_false_alerts_once(db)
    if scope_reset:
        # Old pending work belongs to the previous broad-scope policy.
        pending.clear()
        save_pending_audits(db,pending)
        allowed_ids=today_ids | current_selected_ids
        targets=[item for item in targets if item.ad_id in allowed_ids]

    close_inactive_ad_events(db)
    rounded_area_events_closed=close_rounded_area_events(db)

    # Policy migrations must re-evaluate existing active events even when the
    # source snapshots themselves did not change. Mark the version only after
    # the audit completes successfully so interrupted runs retry safely.
    policy_recheck=db.get_state(AUDIT_POLICY_RECHECK_STATE,'')!='1'
    policy_rechecked_active_events=0
    if policy_recheck:
        active_rows=db.query(
          'SELECT DISTINCT ad_id FROM events WHERE active=1 AND occurred_at>=?',
          [today_start_utc()]
        )
        before=len(targets)
        targets=include_active_event_targets(
          all_items,targets,{row['ad_id'] for row in active_rows}
        )
        policy_rechecked_active_events=len(targets)-before
        enqueue_pending_audits(pending,targets[before:],reason='policy_recheck_strict_tuple_v1')
        save_pending_audits(db,pending)

    rechecked_active_events=0
    if bir_changed:
        # Re-evaluate only violations created today. Yesterday's untouched ads
        # cannot resurface merely because the BIR inventory refreshed.
        active_rows=db.query(
          'SELECT DISTINCT ad_id FROM events WHERE active=1 AND occurred_at>=?',
          [today_start_utc()]
        )
        before=len(targets)
        targets=include_active_event_targets(
          all_items,targets,{row['ad_id'] for row in active_rows}
        )
        rechecked_active_events=len(targets)-before
        enqueue_pending_audits(pending,targets[before:],reason='bir_update_today_only')
        save_pending_audits(db,pending)
    # Commercial listings remain in source history, but are not residential
    # audit candidates and must never create missing-room alerts.
    commercial_ids={item.ad_id for item in all_items if is_commercial_listing(item)}
    # Include inactive historical commercial cards already stuck in the queue.
    for row in db.query("SELECT j.key AS ad_id FROM state s,json_each(s.value) j JOIN kufar_ads a ON a.ad_id=j.key WHERE s.key=? AND json_valid(a.raw_json) AND CAST(json_extract(a.raw_json,'$.category') AS TEXT)='1050'",[PENDING_AUDITS_STATE]):
        commercial_ids.add(str(row['ad_id']))
    for ad_id in commercial_ids:
        pending.pop(ad_id,None)
    targets=[item for item in targets if item.ad_id not in commercial_ids]
    save_pending_audits(db,pending)
    if len(targets)>AUDIT_BATCH_LIMIT:
        targets=targets[:AUDIT_BATCH_LIMIT]
    print(
      f"RADAR_INPUT bir_refreshed={bir_changed} profiles={profile_runs} targets={len(targets)} "
      f"archived_legacy_events={archived_legacy_events} "
      f"cleaned_reappeared_false_alerts={cleaned_reappeared_false_alerts} "
      f"rounded_area_events_closed={rounded_area_events_closed} "
      f"policy_rechecked_active_events={policy_rechecked_active_events} "
      f"rechecked_active_events={rechecked_active_events} "
      f"cleaned_polluted_pending={cleaned_polluted_pending} "
    )

    # Existing profiles audit only incremental NEW/EDITED/REAPPEARED cards.
    # A newly added profile seeds old history silently but still audits rows
    # whose Kufar publication/update time is today in Minsk.
    session=AuditSession(db,[item.ad_id for item in targets],only_targets=True)
    all_new=[]
    notify_new=[]
    resolved_price=[]
    for k in targets:
        prior_active=dict(session.active.get(k.ad_id) or {})
        r=session.audit(k)
        prior_price=prior_active.get('price')
        new_events=session.sync(k,r)
        for e in new_events:
            all_new.append((e,k))
        for e in notifiable_new_events(new_events,prior_active,k.ad_id in kufar_changed_ad_ids):
            notify_new.append((e,k))
        # Only an actual audit-driven closure; never policy migration or ad disappearance.
        remaining=session.active.get(k.ad_id) or {}
        if (prior_price and prior_price.get('id') is not None
                and 'price' not in remaining
                and not any(field in ACTIONABLE_FIELDS for field in remaining)
                and r.get('status')=='OK'):
            resolved_price.append((dict(prior_price),k))
        if r.get('status')=='INSUFFICIENT':
            if k.ad_id in pending:
                pending[k.ad_id]['attempts']=int(pending[k.ad_id].get('attempts') or 0)+1
        else:
            pending.pop(k.ad_id,None)
    statements=session.flush()
    save_pending_audits(db,pending)
    if policy_recheck:
        db.set_state(AUDIT_POLICY_RECHECK_STATE,'1')
    active_by_field,active_by_type=active_event_breakdown(db)
    actionable_new_count=sum(
      1 for event,_item in all_new
      if event.get('field_name') in ACTIONABLE_FIELDS
    )
    actionable_active_count=sum(
      active_by_field.get(field,0) for field in ACTIONABLE_FIELDS
    )
    print(
      f"RADAR_RESULT targets={len(targets)} new_events={len(all_new)} "
      f"actionable_new={actionable_new_count} service_new={len(all_new)-actionable_new_count} "
      f"active_events={sum(active_by_field.values())} actionable_active={actionable_active_count} "
      f"service_active={sum(active_by_field.values())-actionable_active_count} "
      f"active_by_field={active_by_field} active_by_type={active_by_type} statements={statements}"
    )

    local_now=datetime.now(MINSK)

    auto_queue=load_auto_queue(db)
    if auto_chats:
        for event,k in resolved_price:
            notice,keyboard=resolved_price_notification(db,event,k,datetime.now(timezone.utc).isoformat())
            queue_auto_notification(db,auto_queue,auto_chats,notice,keyboard=keyboard)
    if auto_chats and should_live_notify(local_now):
        actionable_new=actionable_event_records(notify_new)
        mass,single_records=split_mass_records(actionable_new)
        for field,profile_id,records in mass:
            text=telegram_html(fmt_mass_event_group(field,profile_id,records))
            times=[fmt_short_dt_minsk(event.get('occurred_at')) for event,_ in records]
            times=[t for t in times if t]
            if times:
                text+='\\n🕒 Обнаружено: '+html.escape(', '.join(dict.fromkeys(times)))
            queue_auto_notification(db,auto_queue,auto_chats,text)
        grouped={}
        for e,k in single_records:
            grouped.setdefault(k.ad_id,{'k':k,'events':[]})['events'].append(e)
        for item in grouped.values():
            queue_auto_notification(
                db,auto_queue,auto_chats,
                telegram_html(fmt_event_group(db,item['events'],item['k'])),
                keyboard=event_link_keyboard(db,item['events'][0],item['k'])
            )
    flush_auto_queue(db,tg,auto_queue,local_now)

    for chat in show_chats-force_chats:
        safe_state_summary(db,tg,chat,keyboard=True)

    for chat in force_chats|joined_chats:
        safe_state_summary(db,tg,chat,keyboard=True)

    for chat in review_chats:
        try:
            send_review_summary(db,tg,chat)
        except Exception as exc:
            print(f'TELEGRAM_SEND_ERROR chat={chat} type={type(exc).__name__} detail={exc}')

if __name__=='__main__':
    try:
        asyncio.run(run())
    except RuntimeError as exc:
        if "exceeded D1's free tier daily row read limit" in str(exc):
            print('RADAR_SKIPPED D1 daily row-read limit reached; automatic runs resume after the UTC reset')
        elif "exceeded D1's free tier daily row write limit" in str(exc):
            print('RADAR_SKIPPED D1 daily row-write limit reached; automatic runs resume after the UTC reset')
        elif 'D1_QUOTA_PAUSE:' in str(exc):
            print(f'RADAR_SKIPPED {exc}; source scan must succeed before comparisons resume')
        else:
            raise

