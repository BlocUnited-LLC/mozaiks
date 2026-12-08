import assert from 'node:assert/strict';

export function verifyDualArtifacts(pair) {
  assert(pair.parent && pair.child);
  assert.notEqual(pair.parent.artifactId, pair.child.artifactId);
  assert.equal(pair.child.parentArtifactId, pair.parent.artifactId);
  assert.equal(pair.parent.appId, pair.child.appId);
  assert.equal(pair.parent.buildRegistryId, pair.child.buildRegistryId);
  for (const version of [pair.parent, pair.child]) {
    assert.match(version.artifactId, /^[a-zA-Z0-9_-]+$/);
    assert.match(version.buildRegistryId, /^[a-zA-Z0-9_-]+$/);
    assert.match(version.sha256, /^[a-f0-9]{64}$/);
  }
  assert.notEqual(pair.parent.sha256, pair.child.sha256);
  assert.deepEqual(pair.parent.inputs, pair.child.inputs);
}

export async function compareReadingPreviews({pair, request, exercise, release, stage = () => {}, parentPreviouslyVerified = false, acceptValidated}) {
  verifyDualArtifacts(pair);
  const {parent, child} = pair;
  const route = `/api/studio/build/artifacts/${child.artifactId}`;
  const query = '?build_registry_id=' + encodeURIComponent(child.buildRegistryId);
  const accept = () => request(route + '/accept' + query, {method: 'POST'});
  stage('reading_child_pending_acceptance');
  const rejected = await accept();
  console.log(JSON.stringify({phase: 'reading_child_pending_acceptance', status: rejected.status()}));
  assert.equal(rejected.status(), 409);
  if (parentPreviouslyVerified) {
    stage('reading_child_only_prior_parent_receipt');
  } else {
    try {
      await exercise(parent, {headingBeforeList: true, expectEmpty: true});
    } finally {
      await release(parent);
    }
  }
  stage('reading_child_revalidation_dispatch');
  const revalidated = await request(route + '/revalidate' + query, {method: 'POST'});
  stage('reading_child_revalidation_result');
  console.log(JSON.stringify({phase: 'reading_child_revalidation_result', status: revalidated.status()}));
  const evidence = await revalidated.json();
  console.log(JSON.stringify({phase: 'reading_child_revalidation_code', code: evidence.code}));
  assert.equal(revalidated.status(), 200);
  stage('reading_child_persisted_validation');
  const stored = await request(route + '/bundle' + query, {method: 'GET'});
  const storedEvidence = await stored.json();
  console.log(JSON.stringify({phase: 'reading_child_persisted_validation', status: stored.status(), ...storedEvidence}));
  assert.equal(stored.status(), 200);
  assert.equal(storedEvidence.artifactMatches, true);
  console.log(JSON.stringify({phase: 'reading_child_validation_state',
    validation: ['pending', 'passed', 'failed', 'running'].includes(evidence.validation_status)
      ? evidence.validation_status : 'unknown'}));
  stage('reading_child_acceptance');
  if (evidence.validation_status !== 'passed') {
    const refused = await accept();
    console.log(JSON.stringify({phase: 'reading_child_acceptance', status: refused.status()}));
    assert.equal(refused.status(), 409);
    throw new Error('reading_child_runtime_validation_unpassed');
  }
  assert.equal(storedEvidence.smoke, 'passed');
  assert.equal(storedEvidence.acceptance, 'passed');
  assert.equal(storedEvidence.build, 'passed');
  const accepted = acceptValidated ? await acceptValidated(child) : await accept();
  console.log(JSON.stringify({phase: 'reading_child_acceptance', status: accepted.status()}));
  assert.equal(accepted.status(), 200);
  try {
    await exercise(child, {headingBeforeList: false, expectEmpty: true});
  } finally {
    await release(child);
  }
}

export async function assertReadingLayout(scope, {headingBeforeList}) {
  const heading = scope.getByRole('heading', {name: 'Reading List', exact: true}).filter({visible: true});
  const book = scope.getByRole('columnheader', {name: 'Book', exact: true}).filter({visible: true});
  const form = scope.getByRole('button', {name: 'Add book', exact: true}).filter({visible: true});
  for (const locator of [heading, book, form]) {
    await locator.waitFor({state: 'visible', timeout: 8000});
    assert.equal(await locator.count(), 1);
  }
  const boxes = await Promise.all([heading.boundingBox(), book.boundingBox(), form.boundingBox()]);
  assert(boxes.every(Boolean));
  assert.equal(boxes[0].y < boxes[1].y, headingBeforeList);
  assert(boxes[0].y < boxes[2].y);
}
