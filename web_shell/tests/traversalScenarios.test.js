/**
 * The reference build prompts in scripts/journeys/ are what every #1198 row
 * and the default live traversal type into Studio. A paid run that starts with
 * a malformed prompt wastes the run, so every file must load through the same
 * strict loader the harness uses, and the reference rows must keep saying that
 * the apps take no money.
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { loadScenario, SCENARIO_SCHEMA_VERSION } from '../live-traversal/scenario.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const journeys = path.resolve(shell, '..', 'scripts', 'journeys');

const REFERENCE_FILES = [
  'tool-lending-library.json',
  'volunteer-shift-board.json',
  'maintenance-request-tracker.json',
];
const SUBSCRIPTIONS_FILE = 'tool-lending-library-subscriptions.json';

const scenarioFiles = () => fs.readdirSync(journeys).filter((name) => name.endsWith('.json')).sort();

test('every reference prompt loads through the strict loader', () => {
  const files = scenarioFiles();
  assert.deepEqual(files, [...REFERENCE_FILES, SUBSCRIPTIONS_FILE].sort());
  for (const name of files) {
    const scenario = loadScenario(path.join(journeys, name));
    assert.ok(scenario.idea.length > 0, `${name} has an idea`);
    assert.ok(scenario.answers.length > 0, `${name} has answers`);
    assert.ok(scenario.anchors.length > 0, `${name} has anchors`);
  }
});

test('the three #1198 reference ideas take no money and are real rows', () => {
  for (const name of REFERENCE_FILES) {
    const scenario = loadScenario(path.join(journeys, name));
    assert.deepEqual(scenario.expectedMoneyFlows, [], `${name} expects no money flows`);
    assert.equal(scenario.testOnly, false, `${name} is a real reference row`);
    assert.ok(
      scenario.answers.some((answer) => /no payments/i.test(answer)),
      `${name} must tell the interview that the app takes no payments`,
    );
  }
});

test('the subscriptions prompt sells a membership and is test-only', () => {
  const scenario = loadScenario(path.join(journeys, SUBSCRIPTIONS_FILE));
  assert.deepEqual(scenario.expectedMoneyFlows, ['subscriptions']);
  assert.equal(scenario.testOnly, true);
  const conversation = [scenario.idea, ...scenario.answers, ...scenario.anchors];
  assert.ok(conversation.every((line) => !/no payments/i.test(line)), 'a selling prompt never says "no payments"');
  assert.ok(conversation.every((line) => !/\$\s?\d/.test(line)), 'prices are typed on the card, never in chat');
});

const writeScenario = (t, doc) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'traversal-scenario-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'scenario.json');
  fs.writeFileSync(file, JSON.stringify(doc), 'utf8');
  return file;
};

const valid = () => ({
  schema_version: SCENARIO_SCHEMA_VERSION,
  idea: 'An idea.',
  answers: ['An answer.'],
  anchors: ['An anchor.'],
  expected_money_flows: [],
  test_only: false,
});

test('a valid scenario loads', (t) => {
  const scenario = loadScenario(writeScenario(t, valid()));
  assert.deepEqual(scenario, {
    idea: 'An idea.',
    answers: ['An answer.'],
    anchors: ['An anchor.'],
    expectedMoneyFlows: [],
    testOnly: false,
  });
});

test('an unknown key is refused', (t) => {
  const file = writeScenario(t, { ...valid(), prices: ['$5'] });
  assert.throws(() => loadScenario(file), /unknown key\(s\) prices/);
});

test('missing keys and malformed fields are refused', (t) => {
  const { test_only: _dropped, ...withoutTestOnly } = valid();
  const cases = [
    [withoutTestOnly, /missing key\(s\) test_only/],
    [{ ...valid(), schema_version: 'mozaiks.traversal_scenario.v0' }, /schema_version/],
    [{ ...valid(), idea: '  ' }, /idea must be a non-empty string/],
    [{ ...valid(), answers: [] }, /answers must be a non-empty array/],
    [{ ...valid(), anchors: ['ok', 3] }, /anchors\[1\]/],
    [{ ...valid(), expected_money_flows: 'subscriptions' }, /expected_money_flows/],
    [{ ...valid(), test_only: 'false' }, /test_only/],
  ];
  for (const [doc, pattern] of cases) {
    assert.throws(() => loadScenario(writeScenario(t, doc)), pattern);
  }
});
