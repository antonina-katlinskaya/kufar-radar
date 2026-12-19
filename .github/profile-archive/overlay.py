"""Generate a shadow worker from an exact current worker; never deploy it."""
from pathlib import Path
import sys
src=Path(sys.argv[1]).read_text()
def replace(old,new):
    global src
    assert src.count(old)==1,"Worker anchor changed; stop"
    src=src.replace(old,new)
src="import {archivedProfiles,linkedArchivedProfile} from './profile-archive.mjs';\n"+src
replace("async function marketAccounts(db,ads) {","export async function marketAccounts(db,ads) {")
replace(" return known;\n}\n// Atomic batches", " const archive=await archivedProfiles(db,ids.filter(id=>!known.has(id)));\n return {known,archive};\n}\n// Atomic batches")
# A still-archived account is not allowed to fall through into ordinary creation.
replace(" WHERE EXISTS(SELECT 1 FROM kufar_ads_live WHERE ad_id=? AND profile_id=?)`)", " WHERE EXISTS(SELECT 1 FROM kufar_ads_live WHERE ad_id=? AND profile_id=?)\n AND NOT EXISTS(SELECT 1 FROM compact_profile_lookup WHERE account_id=?)`)")
replace(".bind(plan.profile,plan.accountId,plan.accountId,plan.profile,plan.accountId,company,contact,now,now,adId,plan.profile);",".bind(plan.profile,plan.accountId,plan.accountId,plan.profile,plan.accountId,company,contact,now,now,adId,plan.profile,plan.accountId);")
replace("mw=ads.size;const accounts=await marketAccounts(db,ads);","mw=ads.size;const {known:accounts,archive}=await marketAccounts(db,ads);")
replace("if(plan.register){const p=ad.account_parameters||[];writes.push(linkedMarketProfile(db,plan,r.id,param(p,'name'),param(p,'contact_person'),now));}\n   if(writes.length)groups.push({writes,profileStatement:plan.register});","if(plan.register){if(archive.has(profile))writes.push(...linkedArchivedProfile(db,archive.get(profile),r.id,profile));else {const p=ad.account_parameters||[];writes.push(linkedMarketProfile(db,plan,r.id,param(p,'name'),param(p,'contact_person'),now));}}\n   if(writes.length)groups.push({writes,profileStatement:plan.register&&!archive.has(profile)});")
Path(sys.argv[2]).write_text(src)
