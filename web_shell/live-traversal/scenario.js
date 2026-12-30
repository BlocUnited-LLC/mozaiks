/**
 * Reference build prompts for the live traversal (scripts/journeys/*.json).
 *
 * A scenario file is the whole conversation the harness has with Studio: the
 * idea it types first, the answers it gives in order, and the anchors it
 * cycles through once the answers run out. The loader is strict, so a typo in
 * a key or a missing field fails before a paid run starts rather than halfway
 * through one.
 */
import fs from 'node:fs';

export const SCENARIO_SCHEMA_VERSION = 'mozaiks.traversal_scenario.v1';

const KEYS = ['schema_version', 'idea', 'answers', 'anchors', 'expected_money_flows', 'test_only'];

const nonEmptyStrings = (value, field, filePath) => {
  if (!Array.isArray(value) || value.length === 0) {
    throw new Error(`${filePath}: ${field} must be a non-empty array of strings`);
  }
  value.forEach((item, index) => {
    if (typeof item !== 'string' || item.trim() === '') {
      throw new Error(`${filePath}: ${field}[${index}] must be a non-empty string`);
    }
  });
  return value;
};

export function loadScenario(filePath) {
  const doc = JSON.parse(fs.readFileSync(filePath, 'utf8'));
  if (doc === null || typeof doc !== 'object' || Array.isArray(doc)) {
    throw new Error(`${filePath}: a scenario must be a JSON object`);
  }
  const unknown = Object.keys(doc).filter((key) => !KEYS.includes(key));
  if (unknown.length > 0) {
    throw new Error(`${filePath}: unknown key(s) ${unknown.join(', ')}`);
  }
  const missing = KEYS.filter((key) => !Object.hasOwn(doc, key));
  if (missing.length > 0) {
    throw new Error(`${filePath}: missing key(s) ${missing.join(', ')}`);
  }
  if (doc.schema_version !== SCENARIO_SCHEMA_VERSION) {
    throw new Error(`${filePath}: schema_version must be ${SCENARIO_SCHEMA_VERSION}`);
  }
  if (typeof doc.idea !== 'string' || doc.idea.trim() === '') {
    throw new Error(`${filePath}: idea must be a non-empty string`);
  }
  const answers = nonEmptyStrings(doc.answers, 'answers', filePath);
  const anchors = nonEmptyStrings(doc.anchors, 'anchors', filePath);
  if (!Array.isArray(doc.expected_money_flows)
      || doc.expected_money_flows.some((flow) => typeof flow !== 'string')) {
    throw new Error(`${filePath}: expected_money_flows must be an array of strings`);
  }
  if (typeof doc.test_only !== 'boolean') {
    throw new Error(`${filePath}: test_only must be true or false`);
  }
  return {
    idea: doc.idea,
    answers: [...answers],
    anchors: [...anchors],
    expectedMoneyFlows: [...doc.expected_money_flows],
    testOnly: doc.test_only,
  };
}
