import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {readFile} from 'node:fs/promises';
import {basename, dirname, join, resolve} from 'node:path';

const product = '08d05134fb7b7bbb29d080d4e39df5531b1d8dd8';

// Call after the existing bootstrap has authenticated its synthetic owner and
// started its disposable loopback Mongo. The existing cleanup consumes this receipt.
export async function registerReadingApproval({python, ownerSession, ownerSubject}) {
  const handoff = resolve(ownerSession);
  const scratch = dirname(handoff);
  assert.equal(basename(handoff), 'owner-session.json');
  const pin = spawnSync('git', ['rev-parse', 'HEAD'], {encoding: 'utf8', timeout: 5000});
  assert.equal(pin.status, 0);
  assert.equal(pin.stdout.trim(), product);
  const seed = spawnSync(python, [
    '-B', '-m', 'pytest', '-q', '-s', '--basetemp', join(scratch, 'reading-approval'),
    '-o', 'addopts=', '-p', 'no:cacheprovider',
    '.local/reading-plan-approval/test_reading_plan_approval.py::test_reading_list_reaches_reviewed_design[True]',
  ], {timeout: 95000, encoding: 'utf8', env: {
    PATH: process.env.PATH, PYTHON_DOTENV_DISABLED: '1',
    PYTHONPATH: [process.cwd(), '.local/reading-list-mongo', '.local/reading-pair-portable'].join(':'),
    MOZAIKS_WORKFLOWS_PATH: resolve('factory_app/workflows'),
    MOZAIKS_GENERATED_ARTIFACTS_PATH: join(scratch, 'generated'),
    MONGO_URI: 'mongodb://127.0.0.1:27028/mozaiksai',
    MOZAIKS_CHECK_READING_LIST_PREVIEW_ADMISSION: '1',
    MOZAIKS_READING_LIST_DISPOSABLE_OWNER_HANDOFF: handoff,
    MOZAIKS_LLM_CONFIG_SKIP_MONGO: '1',
  }});
  if (seed.status !== 0 || !seed.stdout.includes('reading_plan_variant=registered')) {
    throw new Error(seed.error?.code === 'ETIMEDOUT' ? 'reading_plan_seed_timeout' : 'reading_plan_seed_failed');
  }
  const receipt = JSON.parse(await readFile(join(scratch, 'reading-list-workbench.json'), 'utf8'));
  assert.equal(receipt.ownerSubject, ownerSubject);
  assert.match(receipt.archiveSha256, /^[0-9a-f]{64}$/);
  assert(Number.isInteger(receipt.version) && receipt.version > 0);
  return Object.freeze(receipt);
}
