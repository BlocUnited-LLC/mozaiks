import assert from 'node:assert/strict';
import {test} from 'node:test';
import {EventEmitter} from 'node:events';
import {observeApproval, readApprovedPlan} from './reader-v2.mjs';

function fixture(replies) {
  let elapsed = 0;
  const waits = [];
  const receipts = [];
  const read = async timeout => {
    assert(timeout > 0 && timeout <= 4000);
    const result = replies.shift();
    assert(result, 'unexpected additional read');
    if (result instanceof Error) throw result;
    return result;
  };
  const run = () => readApprovedPlan(read, 'plan', (...receipt) => receipts.push(receipt), {
    now: () => elapsed,
    sleep: async ms => { waits.push(ms); elapsed += ms; },
  });
  return {run, waits, receipts};
}

const matched = {status: 200, data: {plan: 'plan'}};

test('only transient empty plans use normal polling; 429 waits at least Retry-After', async () => {
  const {run, waits, receipts} = fixture([
    {status: 200, data: {plan: null}},
    {status: 429, limits: {retry_after: 2, remaining: 0}},
    matched,
  ]);
  await run();
  assert.deepEqual(waits, [250, 2000]);
  assert.deepEqual(receipts.map(([attempt, status, , outcome]) => [attempt, status, outcome]), [
    [1, 200, 'not_ready'], [2, 429, 'rate_backoff'], [3, 200, 'matched'],
  ]);
});

for (const [limits, reason] of [[{}, 'retry_after_unavailable'], [{retry_after: 15}, 'deadline']]) {
  test('429 stops immediately when the wait is ' + reason, async () => {
    const {run, waits, receipts} = fixture([{status: 429, limits}]);
    await assert.rejects(run);
    assert.deepEqual(waits, []);
    assert.deepEqual(receipts, [[1, 429, limits, reason]]);
  });
}

test('timeout is recorded once and never retried', async () => {
  const timeout = new DOMException('timed out', 'TimeoutError');
  const {run, waits, receipts} = fixture([timeout]);
  await assert.rejects(run, error => error === timeout);
  assert.deepEqual(waits, []);
  assert.deepEqual(receipts, [[1, undefined, {}, 'timeout']]);
});

test('unexpected successful payload fails without polling', async () => {
  const {run, waits, receipts} = fixture([{status: 200, data: {plan: 'different'}}]);
  await assert.rejects(run, /unexpected/);
  assert.deepEqual(waits, []);
  assert.deepEqual(receipts, [[1, 200, {}, 'unexpected']]);
});

test('approval observer distinguishes rejected POST, matching dismissal, and no send', async () => {
  const origin = 'http://127.0.0.1:3000';
  for (const status of [429, 200, null]) {
    const page = new EventEmitter();
    const socket = new EventEmitter();
    const receipts = [];
    const primary = new Error('original approval timeout');
    const request = {
      method: () => 'POST',
      url: () => origin + '/api/tool-call/respond?private=never-report',
      postDataJSON: () => ({event_id: 'private-event', response_data: {action: 'approve', private: 'never-report'}}),
    };
    const frame = id => socket.emit('framereceived', {payload: JSON.stringify({
      schema_version: 'mozaiks.ui.event.v1', type: 'ui.dismiss', data: {tool_call_id: id},
    })});
    const run = observeApproval(page, socket, origin, value => receipts.push(value), async () => {
      if (status !== null) {
        page.emit('request', request);
        frame('different-event');
        if (status === 200) frame('private-event');
        page.emit('response', {
          request: () => request, status: () => status,
          headers: () => ({'retry-after': '48', 'x-ratelimit-remaining': '0',
            'x-ratelimit-limit': 'not-a-number', authorization: 'never-report'}),
        });
      }
      throw primary;
    });
    await assert.rejects(run, error => error === primary);
    assert.deepEqual(receipts, [{
      sent: status !== null, httpStatus: status, dismissed: status === 200,
      limits: status === null ? {} : {retry_after: 48, remaining: 0},
    }]);
    assert.equal(page.listenerCount('request'), 0);
    assert.equal(page.listenerCount('response'), 0);
    assert.equal(socket.listenerCount('framereceived'), 0);
  }
});
