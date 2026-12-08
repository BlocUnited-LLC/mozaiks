"""Qualification-only admission for one launcher-selected Reading List transcript."""
from luna_reservation import LunaAppReviewBudgetGateway, _digest, _standard_chat

STAGES = (
    "interview_open", "interview_continue", "research", "design_docs", "app_review",
)
ROLE_SEQUENCES = {
    "interview_open": (("system", "user"),),
    "interview_continue": (("system", "user", "assistant", "user"),),
    "research": (("system", "user"), ("system", "user", "assistant", "user"),
                 ("system", "user", "assistant", "user", "assistant", "user")),
    "design_docs": (("system", "user"),),
}


class ReadingListTranscriptGateway(LunaAppReviewBudgetGateway):
    def __init__(self, *, schema_digests, **kwargs):
        super().__init__(**kwargs)
        if set(schema_digests) != {"interview_open", "interview_continue", "design_docs"}:
            raise ValueError("Expected exact reviewed structured schema identities")
        self._schema_digests = dict(schema_digests)
        self._stage_index = -1
        self._attempt_floor = 0

    def start_stage(self, stage):
        """Called by the in-process fixture only, never by a provider request."""
        next_index = self._stage_index + 1
        if next_index >= len(STAGES) or stage != STAGES[next_index]:
            raise ValueError("Stage is outside the reviewed sequence")
        if self._stage_index >= 0 and self.attempts == self._attempt_floor:
            raise ValueError("No admitted request in the preceding stage")
        self._stage_index = next_index
        self._attempt_floor = self.attempts

    def validate_request(self, request):
        if self._stage_index < 0:
            return False
        stage = STAGES[self._stage_index]
        if stage == "app_review":
            return (self.attempts - self._attempt_floor < 2 and "tools" in request
                    and super().validate_request(request))
        if self.attempts != self._attempt_floor:
            return False

        messages = request.get("messages")
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            return False
        roles = tuple(m.get("role") for m in messages)
        if roles not in ROLE_SEQUENCES[stage]:
            return False
        base = {key: value for key, value in request.items() if key != "messages"}
        expected_digest = self._schema_digests.get(stage)
        schema = base.get("response_format")
        if expected_digest is None:
            if "response_format" in base:
                return False
        elif not isinstance(schema, dict) or _digest(schema) != expected_digest:
            return False
        # Reuse the strict Luna envelope for every message without permitting
        # a system/developer message, tool metadata, or another modality in history.
        if not _standard_chat({**base, "messages": [messages[0], messages[-1]]}):
            return False
        return all(_standard_chat({**base, "messages": [{**message, "role": "user"}]})
                   for message in messages[1:-1])
