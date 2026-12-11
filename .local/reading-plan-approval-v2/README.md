# Reading Plan reader-v2 fixture

Reader-v2 derives its page and Books read contract from the immutable v1 archive
and gives the normal test seed a distinct variant. The selected row supplies a
book ID. The authenticated workflow tool reads the marker from owner-scoped
persistence. The loopback model requires the correlated tool result, and
refuses the peer marker or a marker supplied in the user prompt.

The three planned journeys are A cancel, A confirm, and B confirm. Each admits
three physical synthetic requests (read, approval, terminal), for a shared
ceiling of nine enforced by ModelV2. The original control remains at eight.
The v2 save increments its count atomically with the existing conditional write.

In the existing composed product checkout, copy this directory beside the
original fixture and run the normal assembly selection:

    python -m pytest -q -o 'pythonpath=. .local/reading-list-mongo .local/reading-pair-portable' '.local/reading-plan-approval/test_reading_plan_approval.py::test_reading_list_reaches_reviewed_design[reader-v2]' .local/reading-plan-approval-v2

With the existing isolated owner handoff, the same seed writes the registered
draft receipt and includes fixture version, product commit, and v1 source
archive digest in addition to the generated archive digest. Without the handoff
the offline test uses the existing in-memory store underneath the real writer.

Before dispatch, the proven job must select this seed, pass both synthetic
readers to the browser, seed one book per authenticated reader, stage ModelV2
inside the preview namespace, and feed the verifier snapshots read directly
from the exact job-owned peer Mongo before preview teardown. The v1 workflow
continues to select the v1 seed.
