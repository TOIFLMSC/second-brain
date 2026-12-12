"""Build bounded source fragments and validate provider assertions against them."""

import re
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from second_brain.analysis.fetch import FetchedDocument

SCHEMA_VERSION = "text-grounding-v1"
MAX_FRAGMENT_CHARS = 1600
NUMBERS = re.compile(r"(?<!\d)[+-]?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,:/-]\d+)*(?:[ \t]?%)?")
LINKS = re.compile(
    r"(?i)\b(?:[a-z][a-z0-9+.-]*://|www\.|mailto:)[^\s<>\"']+"
    r"|\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?:#][^\s<>\"']*)?"
    r"|\b(?:localhost|(?:\d{1,3}\.){3}\d{1,3})[/?:#][^\s<>\"']*"
)

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Paragraph = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
UniqueQuote = Annotated[str, StringConstraints(min_length=8, max_length=600)]


class AnalysisInvalid(ValueError):
    """The provider made a claim outside the supported evidence or project snapshot."""


@dataclass(frozen=True)
class Fragment:
    number: int
    start: int
    text: str


@dataclass(frozen=True)
class ProjectContext:
    id: UUID
    revision: int
    name: str
    question: str
    goal: str | None
    constraints: tuple[str, ...]


@dataclass(frozen=True)
class DocumentInput:
    snapshot: FetchedDocument
    fragments: tuple[Fragment, ...]


@dataclass(frozen=True)
class AnalysisInput:
    origin: str
    fragments: tuple[Fragment, ...]
    projects: tuple[ProjectContext, ...]
    documents: tuple[DocumentInput, ...] = ()

    def with_documents(self, snapshots: tuple[FetchedDocument, ...]) -> "AnalysisInput":
        number = len(self.fragments) + 1
        documents = []
        for snapshot in snapshots:
            fragments = source_fragments(snapshot.text, first_number=number)
            documents.append(DocumentInput(snapshot, fragments))
            number += len(fragments)
        return AnalysisInput(self.origin, self.fragments, self.projects, tuple(documents))

    def source_text(self) -> str:
        parts: list[str] = []
        end = 0
        for fragment in self.fragments:
            parts.extend((" " * (fragment.start - end), fragment.text))
            end = fragment.start + len(fragment.text)
        return "".join(parts)


class Quote(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    fragment: int = Field(ge=1)
    quote: UniqueQuote


class ProposalDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_id: UUID
    project_revision: int = Field(ge=1)
    title: Title
    benefit: Paragraph
    counterargument: Paragraph
    check: Paragraph
    uncertainty: Paragraph
    missing_evidence: Paragraph | None
    evidence: list[Quote] = Field(min_length=1, max_length=5)


class AnalysisOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    proposals: list[ProposalDraft] = Field(max_length=16)


@dataclass(frozen=True)
class EvidenceFragment:
    start: int
    end: int
    quote: str
    document: int | None = None


@dataclass(frozen=True)
class GroundedProposal:
    proposal: ProposalDraft
    fragments: tuple[EvidenceFragment, ...]


def source_fragments(body: str, *, first_number: int = 1) -> tuple[Fragment, ...]:
    fragments: list[Fragment] = []
    start = 0
    while start < len(body):
        end = min(start + MAX_FRAGMENT_CHARS, len(body))
        if end < len(body):
            newline = body.rfind("\n", start + MAX_FRAGMENT_CHARS // 2, end)
            if newline != -1:
                end = newline + 1
        text = body[start:end]
        if text.strip():
            fragments.append(Fragment(len(fragments) + first_number, start, text))
        start = end
    return tuple(fragments)


def exact_fragment(
    quote: Quote,
    fragments: dict[int, tuple[int | None, Fragment]],
    protected: dict[int | None, tuple[tuple[int, int], ...]],
) -> EvidenceFragment:
    item = fragments.get(quote.fragment)
    if item is None or not quote.quote.strip():
        raise AnalysisInvalid("Unknown source fragment")
    document, fragment = item
    offset = fragment.text.find(quote.quote)
    if offset < 0 or offset != fragment.text.rfind(quote.quote):
        raise AnalysisInvalid("Quotation must identify one exact span in the fragment")
    start = fragment.start + offset
    end = start + len(quote.quote)
    if any(first < start < last or first < end < last for first, last in protected[document]):
        raise AnalysisInvalid("Quotation cuts through an original number or link")
    return EvidenceFragment(start, end, fragment.text[offset:offset+len(quote.quote)], document)


def protected_spans(source: str) -> tuple[tuple[int, int], ...]:
    return tuple(match.span() for match in NUMBERS.finditer(source)) + tuple(
        (match.start(), match.start() + len(match.group().rstrip(".,;:!?"))) for match in LINKS.finditer(source)
    )


def verify_output(request: AnalysisInput, output: AnalysisOutput) -> tuple[GroundedProposal, ...]:
    fragments: dict[int, tuple[int | None, Fragment]] = {
        fragment.number: (None, fragment) for fragment in request.fragments
    }
    protected: dict[int | None, tuple[tuple[int, int], ...]] = {
        None: protected_spans(request.source_text()),
    }
    for ordinal, document in enumerate(request.documents, 1):
        fragments.update({
            fragment.number: (ordinal, fragment) for fragment in document.fragments
        })
        protected[ordinal] = protected_spans(document.snapshot.text)
    available = {(item.id, item.revision) for item in request.projects}
    seen = set()
    proposals = []
    for proposal in output.proposals:
        target = proposal.project_id, proposal.project_revision
        if target not in available or target in seen:
            raise AnalysisInvalid("Unknown or duplicate confirmed project snapshot")
        seen.add(target)
        evidence = tuple(exact_fragment(item, fragments, protected) for item in proposal.evidence)
        if len(set(evidence)) != len(evidence):
            raise AnalysisInvalid("Duplicate source fragment")
        supported = "\n".join(item.quote for item in evidence)
        drafted = "\n".join((
            proposal.title, proposal.benefit, proposal.counterargument, proposal.check,
            proposal.uncertainty, proposal.missing_evidence or "",
        ))
        if "\0" in drafted:
            raise AnalysisInvalid("Invalid proposal text")
        # Links and quantities in the proposal must come from its own evidence.
        stated_links = {link.rstrip(".,;:!?") for link in LINKS.findall(drafted)}
        supported_links = {link.rstrip(".,;:!?") for link in LINKS.findall(supported)} | {request.origin}
        if stated_links - supported_links:
            raise AnalysisInvalid("Unsupported link")
        if set(NUMBERS.findall(LINKS.sub("", drafted))) - set(NUMBERS.findall(LINKS.sub("", supported))):
            raise AnalysisInvalid("Unsupported quantity")
        proposals.append(GroundedProposal(proposal, evidence))
    return tuple(proposals)
