import assert from 'node:assert/strict';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { expect } from '@playwright/test';

// The signed-in preview fixture owns context creation and the exact draft check.
// All outcome checks below run through the actual preview page and Books API.
export async function exerciseReadingApproval({
  owner, readerA, readerB, previewUrl, receipt, assertPreviewVersion,
  waitForRunOutcome, countCommittedSaves, output,
}) {
  const origin = new URL(previewUrl).origin;
  assert(['127.0.0.1', 'localhost', '[::1]'].includes(new URL(origin).hostname));
  const {artifactId, version, archiveSha256, workflowArtifactId, ownerSubject} = receipt;
  assert(artifactId && workflowArtifactId && Number.isInteger(version) && version > 0);
  assert.match(archiveSha256, /^[0-9a-f]{64}$/);
  assert.equal(ownerSubject, owner.subject);
  assert.equal(typeof waitForRunOutcome, 'function');
  const actors = [owner, readerA, readerB];
  assert.equal(new Set(actors.map(({page}) => page.context())).size, 3);
  assert.equal(new Set(actors.map(({subject}) => subject)).size, 3);
  assert(actors.every(({subject}) => typeof subject === 'string' && subject.length > 0));
  await mkdir(output, {recursive: true});

  async function request({page}, method, action, {bookId} = {}) {
    return page.evaluate(async ({method, action, bookId}) => {
      const key = await window.mozaiksAuth.getAccessToken();
      if (!key) throw new Error('reader_session_missing');
      const url = new URL('/api/modules/books/' + action, location.origin);
      const headers = {Authorization: 'Bearer ' + key};
      if (method === 'GET' && bookId) url.searchParams.set('book_id', bookId);
      const response = await fetch(url, {method, headers, redirect: 'error', cache: 'no-store'});
      return {status: response.status, body: await response.json()};
    }, {method, action, bookId});
  }

  const {page, bookId, expectedPlan} = readerA;
  assert(bookId && expectedPlan);
  const getPlan = (actor, id) => request(actor, 'GET', 'get_plan', {bookId: id});
  const expectPlan = (actor, id, value) => expect.poll(() => getPlan(actor, id), {timeout: 5000})
    .toEqual({status: 200, body: {plan: value}});
  const title = page.getByText('Save your reading plan?', {exact: true}).filter({visible: true});
  const planButton = page.getByRole('button', {name: 'Make a reading plan', exact: true}).filter({visible: true});

  for (const actor of actors) {
    assert.equal(new URL(actor.page.url()).origin, origin);
    await assertPreviewVersion(actor.page, receipt);
  }
  const initialWrites = await countCommittedSaves({artifactId, subject: readerA.subject, bookId});
  assert.equal(initialWrites, 0);
  await expectPlan(readerA, bookId, null);

  await page.setViewportSize({width: 1440, height: 900});
  await planButton.click();
  await expect(title).toBeVisible();
  await expect(page.getByText(expectedPlan, {exact: true}).filter({visible: true})).toBeVisible();
  await page.screenshot({path: join(output, 'reading-plan-approval-desktop.png')});
  const cancelled = waitForRunOutcome({page, artifactId, expected: 'cancelled'});
  await page.getByTestId('approval-action-request_changes').click();
  await cancelled;
  assert.equal(await countCommittedSaves({artifactId, subject: readerA.subject, bookId}), 0);
  await expectPlan(readerA, bookId, null);

  await page.goto(previewUrl, {waitUntil: 'domcontentloaded'});
  await page.setViewportSize({width: 320, height: 844});
  await assertPreviewVersion(page, receipt);
  await planButton.click();
  await expect(title).toBeVisible();
  await expect(page.getByText(expectedPlan, {exact: true}).filter({visible: true})).toBeVisible();
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.screenshot({path: join(output, 'reading-plan-approval-320.png')});
  const completed = waitForRunOutcome({page, artifactId, expected: 'saved'});
  await page.getByTestId('approval-action-approve').click();
  await completed;
  await expectPlan(readerA, bookId, expectedPlan);
  assert.equal(await countCommittedSaves({artifactId, subject: readerA.subject, bookId}), 1);

  await page.goto(previewUrl, {waitUntil: 'domcontentloaded'});
  await page.reload({waitUntil: 'domcontentloaded'});
  await assertPreviewVersion(page, receipt);
  await expectPlan(readerA, bookId, expectedPlan);
  await expectPlan(readerB, bookId, null);
  await expectPlan(readerB, readerB.bookId, null);
  assert.equal(await countCommittedSaves({artifactId, subject: readerA.subject, bookId}), 1);
  return {artifactId, cancelledWrites: 0, approvedWrites: 1, persistedAfterReload: true, foreignReadDenied: true};
}
