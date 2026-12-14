import {NativeBudget} from './native_overlay.mjs';
import assert from 'node:assert/strict';
for(const [msg,category] of [
 ['7500','unknown'],['CHECK constraint failed: stage29_window','trial_meter_constraint'],
 ['CHECK constraint failed: confirmed=1 OR n BETWEEN 0 AND 1 AND b BETWEEN 0 AND 2','trial_meter_constraint'],
 ['CHECK constraint failed: other','sqlite_constraint'],
 ...['read','write'].map(k=>["Your account has exceeded D1's free tier daily row "+k+" limit",'daily_'+k+'_quota'])
]){
 for(const write of [true,false]){
  const b=new NativeBudget(),q=[{sql:write?'UPDATE t SET n=1':'SELECT 1',params:[]}];
  const db={prepare:()=>({bind:()=>null}),batch:async()=>{
   if(write)throw Error('D1_ERROR',{cause:Error(msg+' private-data')});
   return [{success:false,error:msg+' private-data'}];
  }};
  for(let i=0;i<2;i++)await assert.rejects(b.batch(db,q),{message:'D1 halted: '+category});
  assert.equal(b.uncertainWrite,write);
  assert.equal(b.calls,1);
 }
}
