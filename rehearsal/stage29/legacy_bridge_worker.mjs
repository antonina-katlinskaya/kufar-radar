import original,{scan} from '../../cloudflare-bridge/worker.mjs';
import {legacyWorker} from './worker_gate.mjs';
export default legacyWorker(original,scan,'BRIDGE_SCAN_TOKEN',{group:true,scope:'bridge'});
