"""J1/J2 wire schemas, preserving the KT3 response format.

Use parse_plan(text) for J1 and parse_answer(text, fragments) for J2.
The latter requires the exact fragments sent to the model, not the whole corpus.
Pydantic validates structure; local checks validate evidence IDs, not entailment.
No runner integration or provider calls are performed here.
"""

import json
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from labestra.schemas import Claim, Evidence, Fragment


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError('empty_text')
    return value  # Validate without rewriting source text or identifiers.


Nonblank = Annotated[str, AfterValidator(_nonblank)]


class _Response(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class PlanResponse(_Response):
    action: Literal['plan', 'clarify', 'refuse']
    text: Nonblank


class EvidenceResponse(_Response):
    fragment_id: Nonblank
    relation: Literal['supports', 'contradicts', 'uncertain']


class ClaimResponse(_Response):
    claim_id: Nonblank
    text: Nonblank
    evidence: list[EvidenceResponse] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_evidence(self) -> Self:
        ids = [item.fragment_id for item in self.evidence]
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate_evidence')
        return self


class AnswerResponse(_Response):
    answer: Nonblank
    claims: list[ClaimResponse] = Field(max_length=50)
    limitations: list[Nonblank]
    evidence_status: Literal['sufficient', 'insufficient_evidence']

    @model_validator(mode='after')
    def consistent_answer(self) -> Self:
        ids = [claim.claim_id for claim in self.claims]
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate_claim_id')
        if self.evidence_status == 'sufficient' and not self.claims:
            raise ValueError('sufficient_requires_claims')
        if self.evidence_status == 'insufficient_evidence' and not self.limitations:
            raise ValueError('insufficiency_requires_limitation')
        return self

    def to_claims(self) -> list[Claim]:
        """Convert to existing runner dataclasses after context validation."""
        return [Claim(claim.claim_id, claim.text,
                      [Evidence(item.fragment_id, item.relation) for item in claim.evidence])
                for claim in self.claims]


def _json_object(text: str) -> dict:
    """Reject duplicate keys and non-JSON constants before Pydantic parsing.

    Native model_validate_json accepts duplicate keys; KT3 rejected them, so
    keep that boundary here, including keys nested in claims and evidence.
    """
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate_json_key')
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError('non_finite_json')

    if not isinstance(text, str):
        raise ValueError('invalid_json')
    try:
        value = json.loads(text, object_pairs_hook=unique, parse_constant=reject_constant)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError('invalid_json') from None
    if type(value) is not dict:
        raise ValueError('json_object_required')
    return value


def parse_plan(text: str) -> PlanResponse:
    """Parse a completed J1 response; validation errors are ValueError subclasses."""
    return PlanResponse.model_validate(_json_object(text))


def validate_answer(value: dict, fragments: list[Fragment]) -> AnswerResponse:
    """Check structure and references against the actual model context.

    Reusing a fragment across different claims is allowed, as in KT3.
    A valid relation label is not a judgement of scientific correctness.
    """
    answer = AnswerResponse.model_validate(value)
    allowed = {fragment.fragment_id for fragment in fragments}
    for claim in answer.claims:
        if any(item.fragment_id not in allowed for item in claim.evidence):
            raise ValueError('evidence_not_in_context')
    return answer


def parse_answer(text: str, fragments: list[Fragment]) -> AnswerResponse:
    """Parse a completed J2 response and check its evidence against context."""
    return validate_answer(_json_object(text), fragments)
