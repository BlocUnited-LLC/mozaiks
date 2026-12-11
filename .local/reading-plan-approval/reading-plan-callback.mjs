import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire('/opt/mozaiks/web_shell/package.json');
const origin = process.env.READING_PREVIEW_ORIGIN;
const resolver = process.env.READING_BROWSER_RESOLVER;
let phase = 'browser_import';
let browser;

try {
  const { chromium } = require('playwright');
  console.log(JSON.stringify({phase, status: 'passed'}));
  phase = 'fixture_handoff';
  assert.equal(origin, 'http://127.0.0.1:3000');
  assert.match(resolver, /^MAP identity (?:\d{1,3}\.){3}\d{1,3}, EXCLUDE localhost, MAP \* ~NOTFOUND$/);
  let input = '';
  for await (const chunk of process.stdin) {
    input += chunk.toString('utf8');
    assert(input.length <= 12000);
    if (input.endsWith("\n")) break;
  }
  const {receipt, activePreview, actor, issuer} = JSON.parse(input);
  assert.equal(new URL(issuer).host, '127.0.0.1:18182');
  assert.equal(new URL(issuer).pathname, '/realms/native-fixture');
  assert.equal(new URL(issuer).protocol, 'http:');
  assert.equal(actor.subject, receipt.ownerSubject);
  assert.match(receipt.archiveSha256, /^[0-9a-f]{64}$/);
  for (const key of ['appId', 'artifactId', 'buildRegistryId', 'version', 'archiveSha256']) {
    assert(receipt[key]);
    assert.equal(activePreview[key], receipt[key]);
  }
  phase = 'credentialless_browser_start';
  browser = await chromium.launch({headless: true, args: [`--host-resolver-rules=${resolver}`, '--no-proxy-server']});
  const page = await browser.newPage();
  console.log(JSON.stringify({phase, status: 'passed'}));
  phase = 'preview_login';
  await page.goto(origin + '/login', {timeout: 12000});
  await page.getByRole('button', {name: /^Sign in(?: or create account)?$/i}).click({timeout: 9000});
  await page.waitForURL(url => url.href.startsWith(issuer + '/protocol/openid-connect/auth?'), {timeout: 12000});
  phase = 'signed_callback';
  const exchange = page.waitForResponse(response => response.url() === issuer + '/protocol/openid-connect/token'
    && response.request().method() === 'POST', {timeout: 15000});
  void exchange.catch(() => {});
  await page.locator('#username').fill(actor.username, {timeout: 8000});
  await page.locator('#password').fill(actor.password, {timeout: 8000});
  await page.locator('#kc-login').click({timeout: 8000});
  assert.equal((await exchange).status(), 200);
  await page.waitForURL(url => url.origin === origin && url.pathname === '/books', {timeout: 15000});
  console.log(JSON.stringify({phase, status: 'passed'}));
  phase = 'authorized_preview_read';
  await page.waitForFunction(async sub => (await window.mozaiksAuth?.getCurrentUser?.())?.id === sub,
    receipt.ownerSubject, {timeout: 8000});
  const status = await page.evaluate(async () => {
    const token = await window.mozaiksAuth.getAccessToken();
    if (!token) return 0;
    return (await fetch('/api/modules/books/get_plan?book_id=fixture-reader-a-book', {
      headers: {Authorization: 'Bearer ' + token}, redirect: 'error', cache: 'no-store',
    })).status;
  });
  assert.equal(status, 200);
  console.log(JSON.stringify({phase, signedCallback: true, ownerRead: true}));
} catch {
  console.error(JSON.stringify({phase, status: 'failed'}));
  process.exitCode = 1;
} finally {
  try {
    await browser?.close();
  } catch {
    console.error(JSON.stringify({phase: 'browser_close', status: 'failed'}));
    process.exitCode = 1;
  }
}
