-- Install explicitly before any production pointers. No schedule or automatic migration.
-- Each check uses the ad_id primary key; normal new versions have no assigned id.
CREATE TRIGGER IF NOT EXISTS radar_ref_pin_delete_v1
BEFORE DELETE ON kufar_versions
WHEN EXISTS (
  SELECT 1 FROM kufar_ads a WHERE a.ad_id=OLD.ad_id
    AND CASE WHEN substr(a.raw_json,1,15)='{"_radar_ref_v"' AND json_valid(a.raw_json)
             THEN json_extract(a.raw_json,'$.version_id') ELSE NULL END=OLD.id
)
BEGIN
  SELECT RAISE(ABORT,'Radar referenced version cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS radar_ref_pin_update_v1
BEFORE UPDATE OF id,ad_id,raw_json ON kufar_versions
WHEN (OLD.id IS NOT NEW.id OR OLD.ad_id IS NOT NEW.ad_id OR OLD.raw_json IS NOT NEW.raw_json)
  AND EXISTS (
    SELECT 1 FROM kufar_ads a WHERE a.ad_id=OLD.ad_id
      AND CASE WHEN substr(a.raw_json,1,15)='{"_radar_ref_v"' AND json_valid(a.raw_json)
               THEN json_extract(a.raw_json,'$.version_id') ELSE NULL END=OLD.id
  )
BEGIN
  SELECT RAISE(ABORT,'Radar referenced version cannot be changed');
END;

CREATE TRIGGER IF NOT EXISTS radar_ref_pin_replace_v1
BEFORE INSERT ON kufar_versions
WHEN NEW.id>0 AND EXISTS (
  SELECT 1 FROM kufar_versions v JOIN kufar_ads a ON a.ad_id=v.ad_id
  WHERE v.id=NEW.id
    AND CASE WHEN substr(a.raw_json,1,15)='{"_radar_ref_v"' AND json_valid(a.raw_json)
             THEN json_extract(a.raw_json,'$.version_id') ELSE NULL END=v.id
)
BEGIN
  SELECT RAISE(ABORT,'Radar referenced version cannot be replaced');
END;
