// Focused active Bir predicate equivalence, including inactive overrides
// and >512 tombstone fallback. No real D1 or network.
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {NativeOverlay,NativeBudget} from './native_overlay.mjs';
const a=new DatabaseSync(':memory:'),b=new DatabaseSync(':memory:');
const ddl='CREATE TABLE bir_objects(id TEXT PRIMARY KEY,present INTEGER NOT NULL CHECK(present IN (0,1)),house TEXT NOT NULL)';
for(const d of [a,b])d.exec(ddl+';CREATE INDEX active_idx ON bir_objects(present)');
for(let i=0;i<600;i++)a.prepare('INSERT INTO bir_objects VALUES(?,?,?)').run('id'+i,1,'original');
b.exec('CREATE TABLE overlay_revision(id INTEGER PRIMARY KEY,rev INTEGER,expected INTEGER);INSERT INTO overlay_revision VALUES(1,0,0);CREATE TABLE overlay_deleted_bir_objects(id TEXT PRIMARY KEY) WITHOUT ROWID');
b.exec("INSERT INTO bir_objects VALUES('id0',0,'retired'),('id1',1,'changed'),('new',1,'new');INSERT INTO overlay_deleted_bir_objects VALUES('id2')");
function binding(d){
 return {prepare(sql){return {stmt:{sql,params:[]},bind(...params){return {stmt:{sql,params}};}};},async batch(items){return items.map(x=>({success:true,results:d.prepare(x.stmt.sql).all(...x.stmt.params),meta:{rows_read:1,rows_written:0}}));}};
}
const budget=new NativeBudget(40),db=new NativeOverlay(binding(a),binding(b),{bir_objects:{role:'bir',base:true,pk:['id']}},'bir',budget);
const q='SELECT id,house FROM bir_objects WHERE present=1';
const first=await db.query(q);
assert.equal(budget.calls,2);
assert.equal(first.length,599);
assert(!first.some(r=>r.id==='id0'||r.id==='id2'));
assert.equal(first.find(r=>r.id==='id1').house,'changed');
assert(first.some(r=>r.id==='new'));
for(let i=3;i<530;i++)b.prepare('INSERT INTO overlay_deleted_bir_objects VALUES(?)').run('id'+i);
b.exec('UPDATE overlay_revision SET rev=1,expected=0');
const second=await db.query(q);
assert.equal(second.length,72);
assert(second.every(r=>['id1','new'].includes(r.id)||Number(r.id.slice(2))>=530));
assert.equal(budget.calls,5);
assert.equal(a.prepare('SELECT COUNT(*) AS n FROM bir_objects').get().n,600);
console.log('STAGE29_NATIVE_ACTIVE_FILTER '+JSON.stringify({small_tombstone_calls:2,large_tombstone_calls:3,inactive_override_suppressed:true,restored_rows:72,baseline_unchanged:true}));
a.close();b.close();
