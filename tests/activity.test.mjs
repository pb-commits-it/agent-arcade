import {test} from 'node:test';
import assert from 'node:assert/strict';
import {eventAge, receiptLabel} from '../web/activity.js';
test('activity age uses the server observation and monotonic elapsed time',()=>{
 assert.equal(eventAge({server_time:100,received_at:1000},98,3000),4);
 assert.equal(eventAge({server_time:100,received_at:1000},105,2000),0);
});
test('answered and dismissed receipts do not claim to remain pending',()=>{
 assert.equal(receiptLabel('answered'),'Answered.');
 assert.equal(receiptLabel('dismissed'),'Closed without a reply.');
});
