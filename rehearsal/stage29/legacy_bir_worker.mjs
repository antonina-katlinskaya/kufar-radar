import original,{scan} from '../../bir-history/worker.mjs';
import {legacyWorker} from './worker_gate.mjs';
export default legacyWorker(original,scan,'BIR_SCAN_TOKEN',{scope:'bir'});
