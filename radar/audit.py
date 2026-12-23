import json
from decimal import Decimal, InvalidOperation
from .matcher import (
    apply_mismatch_policy,inventory_first_match,match_for_audit_field,match_new,
    mismatch_map,vector
)
from .house_directory import resolved_bir_address
from .store import fp, now, current_bir, inactive_bir
from .collectors.kufar import is_mw_claimed
from .config import settings
from .years import house_year_index, kufar_year
from .matcher import norm_address

def ignored_area_violation(profile_id, field, kufar_value, bir_value):
    """Owner-requested exception: Hatkovskaya's recurring 44.00 -> 44.11 only."""
    if str(profile_id) != '11080367' or field != 'area':
        return False
    try:
        return (Decimal(str(kufar_value).replace(',', '.')) == Decimal('44')
                and Decimal(str(bir_value).replace(',', '.')) == Decimal('44.11'))
    except (InvalidOperation, ValueError, TypeError):
        return False

TRUSTED_PASSPORT_CONFIDENCE={'EXACT','HIGH'}

def _same_value(a,b):
    if a is None or b is None:
        return a is b
    try:
        return float(a)==float(b)
    except (TypeError,ValueError):
        return str(a).strip().casefold()==str(b).strip().casefold()

def _raw_dict(value):
    if isinstance(value,dict): return value
    try:
        parsed=json.loads(value or '{}')
        return parsed if isinstance(parsed,dict) else {}
    except (TypeError,ValueError):
        return {}

def _primary_image_id(version):
    return _raw_dict((version or {}).get('raw_json')).get('primary_image_id')

def listing_replaced(recent_versions):
    """Detect a real card repurpose without treating address/price edits as identity changes."""
    if len(recent_versions or [])<2:
        return False
    latest,previous=recent_versions[0],recent_versions[1]
    core_changes=sum(
      not _same_value(latest.get(field),previous.get(field))
      for field in ('area','rooms')
    )
    if core_changes>=2:
        return True
    title_changed=not _same_value(latest.get('title'),previous.get('title'))
    latest_image=_primary_image_id(latest)
    previous_image=_primary_image_id(previous)
    image_changed=bool(
      latest_image and previous_image and latest_image!=previous_image
    )
    return core_changes>=1 and title_changed and image_changed

def strict_tuple_complete(k):
    return k.price_eur is not None and k.area is not None and k.rooms is not None

def strict_tuple_values(k):
    return {'price':k.price_eur,'area':k.area,'rooms':k.rooms}

def strict_tuple_violation(k,reason):
    return {
      'status':'MISMATCH','ad_id':k.ad_id,'object_key':None,'object_keys':{},
      'confidence':'STRICT_INVENTORY','reason':reason,
      'mismatches':{
        'combination':(
          strict_tuple_values(k),
          'в текущем BIR нет одного объекта, где одновременно совпадают комнаты, площадь и спеццена'
        )
      }
    }

class AuditSession:
    def __init__(self, db, ad_ids=None, *, only_targets=False):
        self.db=db
        if only_targets and ad_ids is None:
            raise ValueError('Explicit target IDs are required for a bounded audit')
        wanted=list(dict.fromkeys(str(ad_id) for ad_id in (ad_ids or [])))
        self._only_target_ids=set(wanted) if only_targets else None
        # The production caller supplies the complete audit target list. If
        # there is nothing to audit, do not read the inventory or event rows.
        self.candidates=current_bir(db) if not only_targets or wanted else []
        self.house_years=house_year_index(self.candidates)
        # Historical inventory is needed only when a current match is
        # insufficient. Preserve eager loading for legacy/unbounded callers.
        self.inactive_candidates=None if only_targets else inactive_bir(db)
        self.active={}
        if only_targets and not wanted:
            active_rows=[]
        elif only_targets and len(wanted)<=75:
            marks=','.join('?' for _ in wanted)
            # The existing (active,ad_id) index bounds the lookup. Without
            # INDEXED BY SQLite can choose the date index and scan every
            # active event, even with a short IN list.
            active_rows=db.query(
              f'SELECT * FROM events INDEXED BY idx_events_active '
              f'WHERE active=1 AND ad_id IN ({marks}) AND occurred_at >= ? '
              'ORDER BY occurred_at,id',[*wanted,settings.live_cutoff_utc]
            )
        else:
            # Avoid repeated index probing for large target batches.
            active_rows=db.query('SELECT * FROM events WHERE active=1 AND occurred_at >= ?',[settings.live_cutoff_utc])
        for r in active_rows:
            if self._only_target_ids is None or str(r['ad_id']) in self._only_target_ids:
                self.active.setdefault(r['ad_id'],{})[r['field_name']]=r
        self.preferred={}
        self.passport_confidence={}
        self.passport_updated_at={}
        self.recent_versions={}
        if wanted:
            for i in range(0,len(wanted),75):
                chunk=wanted[i:i+75]
                marks=','.join('?' for _ in chunk)
                for r in db.query(
                  f'''SELECT ad_id,object_key,confidence,updated_at
                      FROM matches WHERE ad_id IN ({marks})''',chunk
                ):
                    if r.get('ad_id') is not None and r.get('object_key') is not None:
                        ad_id=str(r['ad_id'])
                        self.preferred[ad_id]=str(r['object_key'])
                        self.passport_confidence[ad_id]=str(r.get('confidence') or '')
                        self.passport_updated_at[ad_id]=r.get('updated_at')
                version_rows=db.query(
                  f'''SELECT * FROM (
                        SELECT v.*, ROW_NUMBER() OVER (
                          PARTITION BY ad_id ORDER BY id DESC
                        ) AS recent_rank
                        FROM kufar_versions v WHERE ad_id IN ({marks})
                      ) WHERE recent_rank<=2 ORDER BY ad_id,recent_rank''',chunk
                )
                for row in version_rows:
                    self.recent_versions.setdefault(str(row['ad_id']),[]).append(row)
        self.statements=[]

    def remember_match(self,k,obj,confidence,reason):
        if not obj:
            return
        ts=now()
        self.statements.append((
          'INSERT INTO matches(ad_id,object_key,confidence,reason,updated_at) VALUES(?,?,?,?,?) '
          'ON CONFLICT(ad_id) DO UPDATE SET object_key=excluded.object_key,confidence=excluded.confidence,'
          'reason=excluded.reason,updated_at=excluded.updated_at',
          [k.ad_id,obj.object_key,confidence,reason,ts]
        ))
        self.preferred[k.ad_id]=obj.object_key
        self.passport_confidence[k.ad_id]=confidence
        self.passport_updated_at[k.ad_id]=ts

    def forget_match(self,ad_id,reason):
        self.statements.append(('DELETE FROM matches WHERE ad_id=?',[ad_id]))
        self.preferred.pop(ad_id,None)
        self.passport_confidence.pop(ad_id,None)
        self.passport_updated_at.pop(ad_id,None)
        return reason

    def passport_predates_latest_version(self,ad_id):
        versions=getattr(self,'recent_versions',{}).get(ad_id,[])
        if not versions:
            return False
        latest_at=versions[0].get('observed_at')
        matched_at=getattr(self,'passport_updated_at',{}).get(ad_id)
        if not latest_at or not matched_at:
            return True
        return str(latest_at)>str(matched_at)

    def audit(self,k):
        scoped=getattr(self,'_only_target_ids',None)
        if scoped is not None and str(k.ad_id) not in scoped:
            raise ValueError('Ad is outside the explicit audit target set')
        # Cheap authoritative first filter: if any current BIR object can explain
        # rooms + area (exact or rounded to 0.1) + exact fast-payment price,
        # the Kufar listing is valid. Floor/address/house/unit must not create
        # a false violation in that case.
        inventory_obj=inventory_first_match(k,self.candidates)
        if inventory_obj:
            return {
              'status':'OK','ad_id':k.ad_id,'object_key':inventory_obj.object_key,
              'confidence':'INVENTORY',
              'reason':'Current BIR inventory matches rooms, area and fast-payment price',
              'mismatches':{}
            }

        r=match_new(k,self.candidates)

        preferred=self.preferred.get(k.ad_id)
        trusted=(
          preferred is not None and
          getattr(self,'passport_confidence',{}).get(k.ad_id) in TRUSTED_PASSPORT_CONFIDENCE
        )
        replacement_reason=None
        if (
          trusted and self.passport_predates_latest_version(k.ad_id) and
          listing_replaced(getattr(self,'recent_versions',{}).get(k.ad_id,[]))
        ):
            replacement_reason=self.forget_match(
              k.ad_id,'Kufar card identity changed; previous BIR passport discarded'
            )
            preferred=None; trusted=False

        passport_obj=next(
          (obj for obj in self.candidates if trusted and obj.object_key==preferred),None
        )
        independent={
          field:match_for_audit_field(
            k,self.candidates,field,preferred if passport_obj else None
          )
          for field in ('price','area')
        }
        mismatches={}; object_keys={}; reasons=[]

        # If both independent audits identify the same *different* object, the
        # old Kufar ID has been repurposed even when rooms/floor happen to match.
        independent_objects=[result.obj for result in independent.values() if result.obj]
        strong_new_object=(
          passport_obj and r.obj and r.confidence in {'EXACT','HIGH'} and
          r.obj.object_key!=passport_obj.object_key
        )
        independent_new_object=False
        if passport_obj and len(independent_objects)==2:
            new_keys={obj.object_key for obj in independent_objects}
            independent_new_object=(
              len(new_keys)==1 and passport_obj.object_key not in new_keys
            )
        if passport_obj and (strong_new_object or independent_new_object):
            replacement_reason=self.forget_match(
              k.ad_id,'Current card confidently identifies a new BIR object'
            )
            passport_obj=None; preferred=None; trusted=False

        if replacement_reason:
            reasons.append(replacement_reason)

        # A trusted passport is the primary identity source. Address changes do
        # not break it; price/area are compared directly with the same BIR unit.
        if passport_obj:
            passport_mismatches=apply_mismatch_policy(
              k,passport_obj,mismatch_map(k,passport_obj)
            )
            for field,value in passport_mismatches.items():
                mismatches[field]=value
                object_keys[field]=passport_obj.object_key
            reasons.append('Trusted Kufar-to-BIR object passport')
            if mismatches:
                return {
                  'status':'MISMATCH','ad_id':k.ad_id,
                  'object_key':passport_obj.object_key,'object_keys':object_keys,
                  'confidence':'PASSPORT','reason':'; '.join(reasons),
                  'mismatches':mismatches
                }
            return {
              'status':'OK','ad_id':k.ad_id,'object_key':passport_obj.object_key,
              'confidence':'PASSPORT','reason':'; '.join(reasons),'mismatches':{}
            }

        # Keep address/floor/rooms as internal evidence, but never let the general
        # matcher alone create a price or area accusation.
        if r.obj:
            base=apply_mismatch_policy(k,r.obj,r.mismatches)
            for field,value in base.items():
                if field not in {'price','area'}:
                    mismatches[field]=value
                    object_keys[field]=r.obj.object_key
            reasons.append(r.reason)
        elif r.confidence=='AMBIGUOUS' and r.mismatches:
            for field,value in r.mismatches.items():
                if field not in {'price','area'}:
                    mismatches[field]=value
                    if r.reference: object_keys[field]=r.reference.object_key
            reasons.append(r.reason)

        identified={
          field:result.obj for field,result in independent.items() if result.obj
        }
        identity_keys={obj.object_key for obj in identified.values()}
        identity_conflict=len(identity_keys)>1

        if not identity_conflict:
            for field,result in independent.items():
                if not result.obj:
                    continue
                if vector(k,result.obj).get(field) is False:
                    value=result.mismatches.get(field)
                    if value:
                        mismatches[field]=value
                        object_keys[field]=result.obj.object_key
                reasons.append(result.reason)
        else:
            # The authoritative first filter has already proved that no single
            # current BIR object matches rooms + area + fast-payment price.
            # Different objects explaining price and area separately are
            # therefore a concrete combination violation, not an ambiguity.
            mismatches['combination']=(
              strict_tuple_values(k),
              'в BIR цена и площадь относятся к разным помещениям; единого совпадения тройки нет'
            )
            reasons.append('Independent price and area matching selected different BIR objects')

        if r.obj and r.confidence in {'EXACT','HIGH'}:
            matched_obj=r.obj
        else:
            matched_obj=next(iter(identified.values()),None) or r.obj or r.reference
        if r.obj and r.confidence in {'EXACT','HIGH'}:
            self.remember_match(k,r.obj,r.confidence,r.reason)

        if mismatches:
            actionable={field for field in mismatches if field in {'price','area'}}
            confirmed_by_general_match={
              field for field in actionable
              if r.obj and r.confidence in {'EXACT','HIGH'} and
              object_keys.get(field)==r.obj.object_key
            }
            status=(
              'REVIEW' if set(mismatches)=={'review'} else
              'MISMATCH' if 'combination' in mismatches else
              'PROBABLE' if actionable-confirmed_by_general_match else
              'MISMATCH'
            )
            return {
              'status':status,
              'ad_id':k.ad_id,
              'object_key':None if 'combination' in mismatches else (matched_obj.object_key if matched_obj else None),
              'object_keys':object_keys,
              'confidence':r.confidence,
              'reason':'; '.join(reasons) or r.reason,
              'mismatches':mismatches
            }

        # Two independent checks agreeing on the same object are enough to
        # resolve old events even when the address itself is unusable.
        if matched_obj and (r.obj or len(identified)>=2):
            if not resolved_bir_address(matched_obj):
                return {
                  'status':'REVIEW','ad_id':k.ad_id,'object_key':matched_obj.object_key,
                  'confidence':r.confidence,
                  'reason':'Для дома нет подтверждённого официального адреса',
                  'mismatches':{'review':('требуется проверка','нет адреса дома в справочнике')}
                }
            return {
              'status':'OK','ad_id':k.ad_id,'object_key':matched_obj.object_key,
              'confidence':r.confidence,'reason':'; '.join(reasons) or r.reason,
              'mismatches':{}
            }

        if not is_mw_claimed(k):
            return {'status':'OUT_OF_SCOPE','ad_id':k.ad_id,'reason':'No Minsk World marker and no Bir match','mismatches':{}}

        if r.confidence=='AMBIGUOUS':
            if strict_tuple_complete(k):
                return strict_tuple_violation(
                  k,'Several current BIR candidates are individually plausible, but none matches the full strict tuple'
                )
            return {
              'status':'REVIEW','ad_id':k.ad_id,
              'object_key':r.reference.object_key if r.reference else None,
              'reason':r.reason,
              'mismatches':{'review':('требуется проверка','несколько равнозначных помещений BIR')}
            }

        if self.inactive_candidates is None:
            self.inactive_candidates=inactive_bir(self.db)
        historical=match_new(k,self.inactive_candidates)
        if historical.confidence=='AMBIGUOUS':
            if strict_tuple_complete(k):
                return strict_tuple_violation(
                  k,'No current BIR object matches the full strict tuple; historical candidates are ambiguous'
                )
            return {
              'status':'REVIEW','ad_id':k.ad_id,'reason':'Historical Bir match is ambiguous',
              'mismatches':{'review':('требуется проверка','несколько архивных помещений BIR')}
            }

        if strict_tuple_complete(k) and historical.obj and historical.confidence in {'EXACT','HIGH'}:
            return {
              'status':'NO_BIR_OBJECT',
              'ad_id':k.ad_id,
              'object_key':historical.obj.object_key,
              'reason':historical.reason,
              'mismatches':{'existence':('active Kufar','no matching current Bir object')}
            }

        if strict_tuple_complete(k):
            return strict_tuple_violation(
              k,'No current BIR object matches rooms + rounded/exact area + fast-payment price'
            )

        return {'status':'INSUFFICIENT','ad_id':k.ad_id,'reason':'No confident current or historical Bir match','mismatches':{}}

    def sync(self,k,result):
        scoped=getattr(self,'_only_target_ids',None)
        if scoped is not None and str(k.ad_id) not in scoped:
            raise ValueError('Ad is outside the explicit audit target set')
        ts=now(); status=result.get('status'); mism=result.get('mismatches') or {}; desired={}

        if status=='NO_BIR_OBJECT':
            desired['existence']=('active Kufar','no matching current Bir object','NO_BIR_OBJECT')
        elif status in {'MISMATCH','PROBABLE'}:
            mismatch_type='PROBABLE_MISMATCH' if status=='PROBABLE' else 'NEW_MISMATCH'
            for field,(a,b) in mism.items():
                desired[field]=(
                  json.dumps(a,ensure_ascii=False) if isinstance(a,(dict,list)) else str(a),
                  json.dumps(b,ensure_ascii=False) if isinstance(b,(dict,list)) else str(b),
                  mismatch_type
                )
        elif status=='REVIEW':
            for field,(a,b) in mism.items():
                desired[field]=(str(a),str(b),'NEEDS_REVIEW')

        desired={field:value for field,value in desired.items()
                 if not ignored_area_violation(k.profile_id,field,value[0],value[1])}

        declared = kufar_year(k.raw)
        if declared is not None:
            expected = getattr(self, 'house_years', {}).get(tuple(norm_address(k.address)))
            if expected is not None and expected != declared:
                desired['year'] = (str(declared), str(expected), 'NEW_MISMATCH')

        active=self.active.get(k.ad_id,{})
        new_events=[]

        for field,e in list(active.items()):
            if field not in desired:
                self.statements.append(('UPDATE events SET active=0,resolved_at=? WHERE id=?',[ts,e['id']]))
                del active[field]

        for field,(nv,bv,typ) in desired.items():
            sig=fp([k.ad_id,field,nv,bv]); cur=active.get(field)
            event_object_key=(result.get('object_keys') or {}).get(field,result.get('object_key'))
            if cur and cur.get('signature')==sig:
                if cur.get('event_type')!=typ and cur.get('id') is not None:
                    self.statements.append((
                      'UPDATE events SET event_type=?,object_key=? WHERE id=?',
                      [typ,event_object_key,cur['id']]
                    ))
                    cur['event_type']=typ
                    cur['object_key']=event_object_key
                continue
            if cur and cur.get('id') is not None:
                self.statements.append(('UPDATE events SET active=0,resolved_at=? WHERE id=?',[ts,cur['id']]))

            self.statements.append((
              'INSERT INTO events(ad_id,object_key,event_type,field_name,old_value,new_value,bir_value,active,occurred_at,signature) '
              'VALUES(?,?,?,?,?,?,?,?,?,?)',
              [k.ad_id,event_object_key,typ,field,cur.get('new_value') if cur else None,nv,bv,1,ts,sig]
            ))
            active[field]={
              'id':None,'ad_id':k.ad_id,'object_key':event_object_key,
              'event_type':typ,'field_name':field,'new_value':nv,'bir_value':bv,
              'signature':sig,'active':1,'occurred_at':ts
            }
            new_events.append({
              'event_type':typ,'field_name':field,'ad_id':k.ad_id,
              'old_value':cur.get('new_value') if cur else None,
              'new_value':nv,'bir_value':bv,'object_key':event_object_key,
              'occurred_at':ts
            })

        if active:
            self.active[k.ad_id]=active
        elif k.ad_id in self.active:
            del self.active[k.ad_id]
        return new_events

    def flush(self):
        for i in range(0,len(self.statements),75):
            self.db.batch(self.statements[i:i+75])
        n=len(self.statements)
        self.statements.clear()
        return n

def audit_one(db,k):
    s=AuditSession(db,[k.ad_id]); r=s.audit(k); s.flush(); return r

def sync_events(db,k,result):
    s=AuditSession(db); out=s.sync(k,result); s.flush(); return out

