// Shared assertions for the real notes traversal and its offline browser fixture.
import fs from 'node:fs';
import path from 'node:path';

export function prepareTraversalOutput(defaultDir, notesMode, requestedDir) {
  if (!notesMode) {
    fs.mkdirSync(defaultDir, { recursive: true });
    return defaultDir;
  }
  if (!requestedDir || !path.isAbsolute(requestedDir)) {
    throw new Error('Notes traversal requires an absolute, new MOZAIKS_TRAVERSAL_OUTPUT directory');
  }
  fs.mkdirSync(requestedDir);
  return requestedDir;
}

export async function finishTraversal(receiptPath, generation, metadata, exerciseNotes = null) {
  const journey = generation.ok && exerciseNotes ? {} : null;
  let callbackReturned = false;
  const write = () => {
    const complete = callbackReturned && journey && journey.accepted_artifact && journey.preview_opened
      && journey.baseline_note_created && journey.refinement_submitted && journey.refinement_draft_id
      && journey.refined_create_list_and_search;
    const verdict = journey && !complete
      ? { ...generation, ok: false, outcome: 'NOTES_JOURNEY_FAILED', summary: 'NOTES JOURNEY FAILED - preview or refinement is incomplete' }
      : journey ? { ...generation, outcome: 'VALIDATED_NOTES_JOURNEY', summary: 'VALIDATED NOTES JOURNEY' } : generation;
    fs.writeFileSync(receiptPath, JSON.stringify({ ...verdict, generation_verdict: generation, journey, ...metadata }, null, 2), 'utf8');
    return verdict;
  };
  // An interruption after generation must leave a failing overall receipt.
  let verdict = write();
  if (journey) {
    try {
      await exerciseNotes(journey);
      callbackReturned = true;
    } catch (error) {
      journey.error = String(error.message || error).slice(0, 300);
    }
    verdict = write();
  }
  return verdict;
}

export function validatedDraftId(detail, parentId) {
  if (typeof parentId !== 'string' || !parentId) throw new Error('Original artifact identity is unavailable');
  const id = detail.match(/\bStatus:\s*validated\s*•\s*Draft\s+([A-Za-z0-9_-]+)/i)?.[1];
  if (!id || id === parentId) throw new Error('Refinement did not save a distinct validated draft');
  return id;
}

export function requirePassedDraft(artifacts, draftId, appId) {
  if (typeof draftId !== 'string' || !draftId || typeof appId !== 'string' || !appId) {
    throw new Error('Refined draft or app identity is unavailable');
  }
  const saved = artifacts?.find((artifact) => artifact.artifact_version_id === draftId);
  if (!saved || saved.app_id !== appId || saved.build_family !== 'app_bundle'
      || saved.app_validation_status !== 'passed') {
    throw new Error('Refined draft has no matching passed app validation evidence');
  }
  return saved;
}

// Generated apps choose their own copy ("Note", "Capture Note"), so a field or
// button is found by its role in the form that holds the title, not by wording.
const BODY_NAME = /body|content|note text|details|^\s*note\b(?!\s*title)/i;

// The first visible multiline or body-named field that is not the title field
// itself: a title written as a textarea must never receive the body.
async function noteBodyField(scope, titleField, timeout) {
  // One deadline bounds the whole search; the abandoned search stops at its next step.
  let expired = false;
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => {
      expired = true;
      reject(new Error('No note body field beside the title field'));
    }, timeout);
  });
  const search = async () => {
    const title = await titleField.elementHandle({ timeout });
    const candidates = scope.locator('textarea').or(scope.getByLabel(BODY_NAME)).or(scope.getByPlaceholder(BODY_NAME));
    while (!expired) {
      for (const candidate of await candidates.all()) {
        if (expired) return null;
        if (await candidate.isVisible().catch(() => false)
            && !await candidate.evaluate((element, other) => element === other, title, { timeout })
              .catch(() => true)) {
          return candidate;
        }
      }
      // The live caller passes a FrameLocator, which has no waitForTimeout.
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    return null;
  };
  const searching = search();
  searching.catch(() => {}); // a search that fails after the deadline is already reported
  try {
    return await Promise.race([searching, deadline]);
  } finally {
    clearTimeout(timer);
  }
}

// Generated apps may put the form and the list on different pages (live run 25:
// /capture and /notes). Look on the current page first, then on each page the
// app's navigation offers, all within one deadline.
async function onAnyPage(frame, target, timeout) {
  const deadline = Date.now() + timeout;
  const remaining = () => Math.max(1, deadline - Date.now());
  const shows = (ms) => target.waitFor({ state: 'visible', timeout: ms }).then(() => true, () => false);
  // The current page gets a share of the budget, so the other pages still get theirs.
  if (await shows(Math.min(5000, Math.max(1, timeout / 4)))) return;
  const navigation = frame.getByRole('navigation');
  const entries = navigation.getByRole('link').or(navigation.getByRole('button'));
  const count = await entries.count().catch(() => 0);
  for (let index = 0; index < count && Date.now() < deadline; index += 1) {
    const entry = entries.nth(index);
    if (!await entry.isVisible().catch(() => false)) continue;
    await entry.click({ timeout: remaining() }).catch(() => {});
    // Each page left to try gets an equal share of what remains.
    if (await shows(Math.min(8000, Math.max(1, remaining() / (count - index))))) return;
  }
  await target.waitFor({ state: 'visible', timeout: remaining() });
}

export async function createNote(frame, title, body, timeout = 30000) {
  const titleField = frame.getByLabel(/title/i).or(frame.getByPlaceholder(/title/i)).first();
  if (!await titleField.isVisible().catch(() => false)) {
    const open = frame.getByRole('button', { name: /^(new|add|create)( a)? note$/i }).first();
    if (await open.isVisible().catch(() => false)) await open.click();
  }
  await onAnyPage(frame, titleField, timeout);
  const form = frame.locator('form').filter({ has: titleField }).first();
  const inForm = await form.count() > 0;
  const scope = inForm ? form : frame;
  const bodyField = await noteBodyField(scope, titleField, timeout);
  await titleField.fill(title);
  await bodyField.fill(body);
  const submit = inForm
    ? form.locator('button[type="submit"], input[type="submit"]').first()
    : frame.getByRole('button', { name: /^(save|add|create|capture|submit)( a)?( note)?$/i }).first();
  await submit.click();
  await onAnyPage(frame, frame.getByText(title, { exact: false }).filter({ visible: true }).first(), timeout);
}

export async function verifyTitleSearch(frame, matchingTitle, otherTitle, query, timeout = 30000) {
  const match = frame.getByText(matchingTitle, { exact: false }).filter({ visible: true }).first();
  const other = frame.getByText(otherTitle, { exact: false }).filter({ visible: true }).first();
  // Both records must be present before filtering and after clearing the query.
  await onAnyPage(frame, match, timeout);
  await other.waitFor({ state: 'visible', timeout });
  const search = frame.getByRole('searchbox').or(frame.getByLabel(/search/i))
    .or(frame.getByPlaceholder(/search/i)).first();
  await search.waitFor({ state: 'visible', timeout });
  await search.fill(query);
  await match.waitFor({ state: 'visible', timeout });
  await other.waitFor({ state: 'hidden', timeout });
  await search.fill('');
  await match.waitFor({ state: 'visible', timeout });
  await other.waitFor({ state: 'visible', timeout });
}
