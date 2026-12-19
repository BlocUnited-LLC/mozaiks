import assert from 'node:assert/strict';
import test from 'node:test';
import {readFileSync} from 'node:fs';
import {
  createReadingListNetworkGuard, NETWORK_CATEGORIES, MAX_NETWORK_COUNT,
} from '../playwright/fixtures/readingListNetworkGuard.js';

function requestDouble(url, kind = 'xhr') {
  const calls = {continued: 0, aborted: 0};
  return {calls, route: {
    request: () => ({url: () => url, resourceType: () => kind}),
    continue: () => {calls.continued++;},
    abort: () => {calls.aborted++;},
  }};
}

test('owned loopback requests retain the existing permit rule', () => {
  const external = [], guard = createReadingListNetworkGuard(external);
  for (const url of ['http://127.0.0.1:8123/books', 'http://localhost/api', 'http://[::1]/login']) {
    const item = requestDouble(url); guard.handle(item.route);
    assert.deepEqual(item.calls, {continued: 1, aborted: 0});
  }
  assert.deepEqual(external, []);
  assert.deepEqual(guard.counts(), Object.fromEntries(NETWORK_CATEGORIES.map(key => [key, 0])));
});

test('positive control: an intentional external request aborts and fails the unchanged final gate', () => {
  const external = [], snapshots = [];
  const guard = createReadingListNetworkGuard(external, value => snapshots.push(value));
  const item = requestDouble('https://external.invalid/private-record?token=synthetic-secret');
  guard.handle(item.route);
  assert.deepEqual(item.calls, {continued: 0, aborted: 1});
  assert.throws(() => assert.deepEqual(external, []), {name: 'AssertionError'});
  assert.deepEqual(external, ['other_external']);
  const published = JSON.stringify(snapshots);
  for (const forbidden of ['external.invalid', 'private-record', 'synthetic-secret', 'token', 'https']) {
    assert.equal(published.includes(forbidden), false);
  }
});

test('stylesheet and font categories change diagnostics only; all external requests abort', () => {
  const external = [], guard = createReadingListNetworkGuard(external);
  for (const [url, kind] of [
    ['https://fonts.googleapis.com/css2?family=Synthetic', 'stylesheet'],
    ['https://font.invalid/private.woff2', 'font'],
    ['https://asset.invalid/style.css', 'stylesheet'],
  ]) {
    const item = requestDouble(url, kind); guard.handle(item.route);
    assert.deepEqual(item.calls, {continued: 0, aborted: 1});
  }
  assert.deepEqual(guard.counts(), {
    external_font_stylesheet: 1, external_font_binary: 1, other_external: 1,
  });
  assert.throws(() => assert.deepEqual(external, []), {name: 'AssertionError'});
});

test('a diagnostic write failure or malformed request cannot permit external traffic', () => {
  const external = [], guard = createReadingListNetworkGuard(external, () => {throw Error('synthetic');});
  const item = requestDouble('not a URL'); guard.handle(item.route);
  assert.deepEqual(item.calls, {continued: 0, aborted: 1});
  assert.deepEqual(external, ['other_external']);
});

test('counts and retained violation entries are bounded without clearing the gate', () => {
  const external = [], guard = createReadingListNetworkGuard(external);
  const item = requestDouble('https://external.invalid/');
  for (let i = 0; i < MAX_NETWORK_COUNT + 2; i++) guard.handle(item.route);
  assert.equal(item.calls.aborted, MAX_NETWORK_COUNT + 2);
  assert.equal(guard.counts().other_external, MAX_NETWORK_COUNT);
  assert.equal(external.length, MAX_NETWORK_COUNT);
  assert.throws(() => assert.deepEqual(external, []), {name: 'AssertionError'});
});

test('both real browser contexts use this guard and retain the empty-external assertion', () => {
  const source = readFileSync(new URL('../playwright/generated-ui/reading-list.real-host.acceptance.spec.js', import.meta.url), 'utf8');
  assert.equal(source.split("route('**/*',network.handle)").length - 1, 2);
  assert.ok(source.includes('expect(external).toEqual([]);'));
  assert.ok(source.indexOf("mark('no_page_errors')") < source.indexOf('expect(external).toEqual([]);'));
  assert.ok(source.indexOf('expect(external).toEqual([]);') < source.indexOf("mark('peer_isolation_verified')"));
});
