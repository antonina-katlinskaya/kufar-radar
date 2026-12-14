// Compute the existing Bridge projection offline. No credentials or external writes.
import {propose} from '../stage24/bridge.mjs';
import {readFileSync} from 'node:fs';
const {queue,matches}=JSON.parse(readFileSync(0,'utf8'));
const out=[];
for(const [i,item] of queue.entries()){
  let query=null, batch=null;
  const bir={prepare:sql=>({bind:(...args)=>({all:async()=>{
    query=[sql,args];return {results:matches?.[i]??[]};
  }})})};
  const bridge={prepare:sql=>({bind:(...args)=>[sql,args]}),batch:async rows=>{batch=rows;}};
  const ad=JSON.parse(item.payload);
  if(String(ad.id)!==item.ad_id)throw Error('Queue key mismatch');
  await propose(bir,bridge,ad,item.version);
  out.push(matches?batch:query);
}
process.stdout.write(JSON.stringify(out));
