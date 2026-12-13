import assert from 'node:assert/strict';
import { expect } from '@playwright/test';

// Reject the first control-plane request just as Studio does when only OpenAI is available.
export async function chooseOpenAIForStart(page, button, endpoint = '**/api/workflows/trigger') {
  const options = request => {
    const body = request.postDataJSON();
    return Array.isArray(body) ? body[2] : body;
  };
  const model = body => body.refinement_model ?? body.trigger_payload?.refinement_request?.refinement_model;
  let first;
  await page.route(endpoint, route => {
    first = options(route.request());
    return route.fulfill({ status: 422, json: { detail: {
      code: 'studio_model_choice_required', message: 'Choose an available model.',
      models: [{ id: 'openai', label: 'OpenAI' }],
    } } });
  }, { times: 1 });
  await button.click();
  const picker = page.getByRole('combobox', { name: 'AI model' });
  await expect(picker).toHaveValue('');
  await expect(button).toBeDisabled();
  assert.equal(model(first), undefined);
  await picker.selectOption('openai');
  const sent = page.waitForRequest(endpoint);
  await button.click();
  const confirmed = options(await sent);
  assert.equal(model(confirmed), 'openai');
  assert.equal(confirmed.build_registry_id, first.build_registry_id);
}
