// A delayed cache read may only fill a gap. A live event or a server denial
// for the same chat and tool call takes precedence over that pending read.
export function scheduleArtifactRestore(revisionRef, restore, schedule = setTimeout) {
  const revision = revisionRef?.current;
  return schedule(() => {
    if (revisionRef?.current === revision) restore();
  }, 100);
}
