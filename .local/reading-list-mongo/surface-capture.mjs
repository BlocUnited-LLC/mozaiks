import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';

export function observeWorkflowUi(page) {
  const events = [];
  page.on('websocket', socket => socket.on('framereceived', ({ payload }) => {
    try {
      const frame = JSON.parse(payload.toString());
      const event = frame.data ?? frame;
      if (!['ui.render', 'chat.tool_call'].includes(frame.type)) return;
      events.push({
        component: event.component_type ?? event.component ?? event.tool_name,
        display: event.display ?? event.display_mode,
        call: event.tool_call_id,
      });
    } catch {
      // Ignore non-JSON transport frames.
    }
  }));
  return events;
}

// Use fixture-owned synthetic accounts and visible locators from each live app.
export async function captureSurface({
  name, panel, transcript, summary, nextAction, events, call, component, display, output,
}) {
  assert.ok(call, 'Match the exact tool call observed in the live session');
  assert.ok(events.some(event => event.call === call && event.component === component &&
    event.display === display), 'Expected an explicit UI destination on the matching event');
  await panel.waitFor({ state: 'visible' });
  await panel.getByText(summary, { exact: true }).waitFor({ state: 'visible' });
  assert.equal(await panel.getByText(summary, { exact: true }).count(), 1);
  if (transcript) {
    const transcriptCopies = await transcript.getByText(summary, { exact: true }).count();
    assert.equal(transcriptCopies, 0, 'Summary repeated in adjacent chat');
  }
  if (nextAction) await panel.getByRole('button', { name: nextAction }).waitFor({ state: 'visible' });
  const rendered = await panel.evaluate(node => ({
    text: node.innerText,
    collapsed: [...node.querySelectorAll('details:not([open]) summary')].map(item => item.innerText),
    fits: node.scrollWidth <= node.clientWidth,
  }));
  assert.ok(rendered.fits, 'Surface overflows horizontally');
  await panel.screenshot({ path: path.join(output, name + '.png') });
  await writeFile(path.join(output, name + '.json'), JSON.stringify({ component, display, ...rendered }, null, 2));
}

export async function reopenSavedPlan(page, openPlan, expectedIdentity, readIdentity) {
  await page.reload();
  await openPlan();
  assert.equal(await readIdentity(), expectedIdentity, 'Reload must reopen the same persisted plan');
  await page.setViewportSize({ width: 320, height: 800 });
  await openPlan();
  assert.equal(await readIdentity(), expectedIdentity, 'Narrow view must retain the same saved identity');
}
