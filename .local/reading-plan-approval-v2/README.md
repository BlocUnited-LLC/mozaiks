The v2 fixture derives its page and Books read contract from the original archive
digest. The selected row supplies a book ID. The read tool must obtain its marker
through authenticated workflow module dispatch. The scripted reply parser
requires the matching tool turn and rejects the peer marker.

The three planned journeys are A cancel, A confirm, and B confirm. Each permits
three physical model requests (read call, approval call, terminal result), for
a shared ceiling of nine. Duplicate approval must reuse the existing UI response
and must not consume a new model request. The v1 control remains at eight.

This directory contains fixture sources and offline checks. Before a public job,
the v2 source still needs normal workflow-bundle assembly and a registered draft
receipt, actor and book seeding in the existing launcher, a bounded loopback
server using this parser, and independent Mongo receipts. Do not dispatch v1
as a substitute for the v2 acceptance.
