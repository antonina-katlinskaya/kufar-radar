import {startRpc} from '../stage28/overlay_node.mjs';
import {drain} from '../stage24/bridge.mjs';

const config=process.argv[2];
if(!config || process.env.STAGE29_SCHEDULED_SLOT)throw Error('Expected unscheduled recovery');
const rpc=startRpc(['-m','rehearsal.stage29.remote_rpc',config,'bridge']);
try {
  if(!(await rpc.call({op:'admission'})).admitted)throw Error('Recovery refused');
  const env={ADS_DB:rpc.binding('ads'),BIR_DB:rpc.binding('bir'),BRIDGE_DB:rpc.binding('bridge')};
  // Admission caps the queue at 85. Never scan new sources during recovery.
  const result=await drain(env,100);
  if(result.limitReached || (await env.ADS_DB.prepare('SELECT ad_id FROM pending_proposals LIMIT 1').all()).results.length)
    throw Error('Outstanding proposals');
  if(!(await rpc.call({op:'finish'})).released)throw Error('Unconfirmed release');
} catch(error) {
  try {await rpc.call({op:'abort'});} catch {console.error('Unconfirmed recovery owner retained');}
  throw error;
} finally {await rpc.close();}
