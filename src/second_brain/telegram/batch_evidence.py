"""Ground batch analysis in message-local spans, under exact retention checks."""

from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.analysis.extract import (
    AnalysisInput,
    AnalysisInvalid,
    AnalysisOutput,
    Fragment,
    Paragraph,
    ProjectContext,
    Title,
    safe_output,
    source_fragments,
    verify_output,
)
from second_brain.analysis.redaction import redacted
from second_brain.telegram.batch_analysis_models import (
    BatchAnalysisAttempt,
    BatchAnalysisInput,
    BatchAnalysisResult,
)
from second_brain.telegram.batch_models import BatchVersion
from second_brain.telegram.batch_planning import Member
from second_brain.telegram.batch_store import (
    BatchScope,
    exact_members,
    latest_versions,
    member_rows,
    messages_for,
)


class Span(BaseModel):
    model_config = ConfigDict(extra="forbid")

    member: int
    start: int
    end: int


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title
    benefit: Paragraph
    counterargument: Paragraph
    check: Paragraph
    uncertainty: Paragraph
    missing_evidence: Paragraph | None


class StoredFinding(Finding):
    evidence: list[Span]


class QuoteView(BaseModel):
    message_id: int
    revision_id: UUID
    origin: str
    start: int
    end: int
    quote: str


class FindingView(Finding):
    evidence: list[QuoteView]


class ResultView(BaseModel):
    id: UUID
    source_id: UUID
    batch_id: UUID
    version: int
    current: bool
    project_id: UUID
    project_revision: int
    created_at: datetime
    finding: FindingView


@dataclass(frozen=True)
class Evidence:
    request: AnalysisInput
    offsets: tuple[tuple[int, int], ...]

    def ground(self, output: AnalysisOutput) -> StoredFinding | None:
        if not safe_output(output):
            raise AnalysisInvalid("The batch response contains a protected value or link")
        grounded = verify_output(self.request, output)
        if not grounded:
            return None
        finding = grounded[0]
        spans = []
        for item in finding.fragments:
            for ordinal, (start, end) in enumerate(self.offsets):
                if start <= item.start < item.end <= end:
                    spans.append(Span(member=ordinal, start=item.start - start, end=item.end - start))
                    break
            else:
                raise AnalysisInvalid("A batch quotation must belong to one exact message")
        return StoredFinding(**finding.proposal.model_dump(exclude={"project_id", "project_revision", "evidence"}), evidence=spans)


def build_evidence(members: list[Member], project: ProjectContext) -> Evidence:
    fragments: list[Fragment] = []
    offsets = []
    base = 0
    for ordinal, member in enumerate(members, 1):
        body = member.message.text
        fragments.extend(replace(fragment, message_number=ordinal) for fragment in source_fragments(
            body, first_number=len(fragments) + 1, first_offset=base,
        ))
        offsets.append((base, base + len(body)))
        base += len(body) + 2
    request = AnalysisInput("https://example.invalid", tuple(fragments), (project,))
    masked = redacted(request.source_text())
    request = replace(request, fragments=tuple(replace(
        fragment, masked_text=masked[fragment.start:fragment.start + len(fragment.text)],
    ) for fragment in request.fragments))
    return Evidence(request, tuple(offsets))


def analysis_members(db: Session, scope: BatchScope, row: BatchVersion, *, current: bool) -> list[Member] | None:
    if row.policy_ref != scope.grant.policy_ref or row.merged_into is not None:
        return None
    stored = member_rows(db, scope, [row]).get((row.batch_id, row.version), [])
    messages = messages_for(db, scope, current=current, capture_ids={item.capture_id for item in stored}, derived=True)
    members = exact_members(row, stored, messages)
    if members:
        scope.protect(members)
    return members


def load_result(db: Session, scope: BatchScope, batch_id: UUID, version: int) -> ResultView | None:
    key = (*scope.key, batch_id, version)
    attempt = db.get(BatchAnalysisAttempt, (*key, scope.grant.project_id, scope.grant.project_revision))
    if attempt is None or attempt.state != "ready":
        return None
    result = db.get(BatchAnalysisResult, (*scope.key, attempt.attempt_id))
    row = db.get(BatchVersion, key)
    latest = latest_versions(db, scope).get(batch_id)
    if result is None or row is None or latest is None or result.retained_until <= scope.now:
        return None
    if (result.batch_id, result.version, result.project_id, result.project_revision) != (
        batch_id, version, attempt.project_id, attempt.project_revision,
    ):
        return None
    current = latest.version == version
    members = analysis_members(db, scope, row, current=current)
    if not members:
        return None
    all_inputs = set(db.scalars(select(BatchAnalysisInput.capture_id).where(
        BatchAnalysisInput.workspace_id == scope.key[0], BatchAnalysisInput.source_id == scope.key[1],
        BatchAnalysisInput.result_id == result.id,
    )))
    if all_inputs != {member.message.capture_id for member in members}:
        return None
    try:
        stored = StoredFinding.model_validate(result.body, strict=True)
    except ValidationError:
        return None
    quotes = []
    for span in stored.evidence:
        if not 0 <= span.member < len(members):
            return None
        message = members[span.member].message
        if not 0 <= span.start < span.end <= len(message.text):
            return None
        quotes.append(QuoteView(
            message_id=message.id, revision_id=message.revision_id, origin=message.origin,
            start=span.start, end=span.end, quote=message.text[span.start:span.end],
        ))
    if not quotes:
        return None
    scope.read_until = min(scope.read_until, result.retained_until)
    return ResultView(
        id=result.id, source_id=result.source_id, batch_id=batch_id, version=version, current=current,
        project_id=result.project_id, project_revision=result.project_revision, created_at=result.created_at,
        finding=FindingView(**stored.model_dump(exclude={"evidence"}), evidence=quotes),
    )
