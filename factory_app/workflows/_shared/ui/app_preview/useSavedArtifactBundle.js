import { useEffect, useState } from 'react';
import { studioFetch } from '../../../../app/admin/pages/studioApi.js';

export function useSavedArtifactBundle(targetAppId, buildRegistryId, artifactVersionId, refresh = 0) {
  const [loaded, setLoaded] = useState(null);
  const requestKey = JSON.stringify([targetAppId, buildRegistryId, artifactVersionId, refresh]);
  useEffect(() => {
    if (!targetAppId || !buildRegistryId || !artifactVersionId) return undefined;
    let cancelled = false;
    const controller = new AbortController();
    async function load() {
      try {
        const response = await studioFetch(
          `/api/studio/build/artifacts/${encodeURIComponent(artifactVersionId)}/bundle?build_registry_id=${encodeURIComponent(buildRegistryId)}`,
          { signal: controller.signal },
        );
        const body = await response.json().catch(() => null);
        if (!response.ok) throw new Error(body?.detail || `Saved build unavailable (${response.status}).`);
        const workbench = body?.workbench;
        if (body?.artifact_version_id !== artifactVersionId || body?.app_id !== targetAppId
          || body?.build_family !== 'app_bundle' || workbench?.build_family !== 'app_bundle'
          || workbench?.artifact_version_id !== artifactVersionId || workbench?.target_app_id !== targetAppId
          || workbench?.build_registry_id !== buildRegistryId || body?.review?.artifact_version_id !== artifactVersionId
          || body?.review?.app_id !== targetAppId || body?.review?.artifact_kind !== 'app_bundle') {
          throw new Error('The saved build response does not match the selected app and version.');
        }
        if (!cancelled) setLoaded({ requestKey, body });
      } catch (error) {
        if (!cancelled) setLoaded({ requestKey, error: error instanceof Error ? error.message : 'Saved build unavailable.' });
      }
    }
    load();
    return () => { cancelled = true; controller.abort(); };
  }, [targetAppId, buildRegistryId, artifactVersionId, requestKey]);
  return loaded?.requestKey === requestKey ? loaded : { body: null, error: null };
}

export function verifiedBundle(body) {
  const evidence = body?.review?.validation_result;
  const acceptance = evidence?.app_bundle_acceptance_result || body?.workbench?.integration_test_result;
  const buildStatus = body?.workbench?.app_validation_status;
  return body?.review?.validation_status === 'passed' && buildStatus === 'passed' && acceptance?.passed === true;
}

export function canRetrySavedValidation(review) {
  const evidence = review?.validation_result;
  const acceptance = evidence?.app_bundle_acceptance_result;
  return review?.can_revalidate === true && (
    ['pending', 'skipped'].includes(review.validation_status)
    || evidence?.app_validation_result?.infrastructure_failure === true
    || acceptance?.infrastructure_failure === true
    || acceptance?.status === 'pending'
    || acceptance?.app_runtime_smoke?.failed_tests?.some(({check}) =>
      ['smoke.observer', 'smoke.error', 'smoke.environment', 'smoke.container', 'smoke.cleanup'].includes(check))
  );
}
