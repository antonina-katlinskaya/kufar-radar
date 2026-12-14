import test from 'node:test';
import assert from 'node:assert/strict';
import {gunzipSync} from 'node:zlib';
import {createHash} from 'node:crypto';
import {packRaw} from './worker.mjs';

test('lossless gzip storage preserves every byte and year/category projection',async()=>{
 const obj={account_id:'synthetic-test',category:1010,ad_parameters:[{p:'year_built',v:[2027]},{p:'category',v:1010},{p:'size',v:'42.5'}],account_parameters:[{p:'contact_person',v:'Имя'}],nested:{text:'Описание квартиры '.repeat(400),values:[1,null,true]}};
 const raw=JSON.stringify(obj),stored=await packRaw(raw),p=JSON.parse(stored);
 assert.equal(p._radar_raw_v,1);assert.equal(p.category,obj.category);
 assert.equal(p.account_id,obj.account_id);assert.deepEqual(p.account_parameters,obj.account_parameters);
 assert.deepEqual(p.ad_parameters,obj.ad_parameters.slice(0,2));
 const restored=gunzipSync(Buffer.from(p._radar_raw_gzip,'base64'));
 assert.equal(restored.toString('utf8'),raw);
 assert.equal(createHash('sha256').update(restored).digest('hex'),p._radar_raw_sha256);
 assert.ok(Buffer.byteLength(stored)<Buffer.byteLength(raw));
 assert.equal(await packRaw(stored),stored);
 assert.equal(await packRaw('{}'),'{}');
});
