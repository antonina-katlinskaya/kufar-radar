import {test} from 'node:test';
import assert from 'node:assert/strict';
import {dailyQuotaKind} from './quota.mjs';
test('generic errors and rate limits are not daily quotas',()=>{
 for(const message of ['Internal error','Rate limit exceeded','Daily limit not reached','Database size limit exceeded']) assert.equal(dailyQuotaKind([{code:7500,message}]),null);
});
test('explicit daily read and write exhaustion',()=>{
 assert.equal(dailyQuotaKind([{message:'Daily rows read limit exceeded'}]),'read');
 assert.equal(dailyQuotaKind([{message:'Daily rows written quota exhausted'}]),'write');
});
