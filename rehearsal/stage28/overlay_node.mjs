import {spawn} from 'node:child_process';
import {createInterface} from 'node:readline';
export function startOverlay(root,baseline){return startRpc(['-m','rehearsal.stage28.overlay_rpc',root,baseline]);}
export function startRpc(args){
 const p=spawn('python',args,{stdio:['pipe','pipe','inherit']});
 const waiting=[];let ended=false;
 createInterface({input:p.stdout}).on('line',line=>{
  const task=waiting.shift();if(!task)throw Error('Unexpected overlay RPC response');
  try{const r=JSON.parse(line);if(!r.ok)task.reject(Error(r.error));else task.resolve(r.result);}catch(e){task.reject(e);}
 });
 p.on('exit',code=>{ended=true;for(const x of waiting.splice(0))x.reject(Error('Overlay RPC exited '+code));});
 function call(req){return new Promise((resolve,reject)=>{if(ended)return reject(Error('Overlay RPC stopped'));waiting.push({resolve,reject});p.stdin.write(JSON.stringify(req)+'\n');});}
 function binding(role,fault=()=>false){
  const read=(sql,params)=>call({op:'query',role,sql,params});
  const write=async(items)=>{
   for(const i of items)if(i.owner!==role||fault(role,i))throw Error('injected transactional failure');
   return call({op:'batch',role,stmts:items.map(x=>[x.sql,x.args])});
  };
  return {prepare(sql){const make=(...args)=>{const item={owner:role,sql,args};return {item,all:async()=>({results:await read(sql,args)}),first:async()=>(await read(sql,args))[0]??null,run:async()=>write([item])};};return {...make(),bind:make};},batch:items=>write(items.map(x=>x.item)),read,write};
 }
 return {binding,call,async close(){p.stdin.end();if(!ended)await new Promise(r=>p.once('exit',r));}};
}
