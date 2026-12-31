"""Build bounded source fragments and validate provider assertions against them."""

import re
from dataclasses import dataclass, replace
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from second_brain.analysis.fetch import FetchedDocument
from second_brain.analysis.ocr import MIN_CONFIDENCE
from second_brain.analysis.redaction import LINKS, redacted

SCHEMA_VERSION = "text-grounding-v1"
MAX_FRAGMENT_CHARS = 1600
NUMBERS = re.compile(r"(?<!\d)[+-]?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,:/-]\d+)*(?:[ \t]?%)?")

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Paragraph = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
UniqueQuote = Annotated[str, StringConstraints(min_length=8, max_length=600)]


class AnalysisInvalid(ValueError):
    """The provider made a claim outside the supported evidence or project snapshot."""


class ProtectedText(AnalysisInvalid):
    """A claim or quotation would expose hidden content."""


@dataclass(frozen=True)
class OCRReference:
    image_digest: str
    version: int
    line: int


@dataclass(frozen=True)
class Fragment:
    number: int
    start: int
    text: str
    ocr: OCRReference | None = None
    masked_text: str | None = None
    message_number: int | None = None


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
    ocr_fragments: tuple[Fragment, ...] = ()
    review_notes: str | None = None
    previous_notes: tuple[str, ...] = ()
    focus_from: int | None = None

    def with_documents(
        self, snapshots: tuple[FetchedDocument, ...], *, allow_pdf_ocr: bool = False,
    ) -> "AnalysisInput":
        number = len(self.fragments) + len(self.ocr_fragments) + 1
        documents = []
        for snapshot in snapshots:
            fragments: list[Fragment] = []
            if snapshot.pdf_pages:
                masked = redacted(snapshot.text)
                scanned = {page.page: page for page in snapshot.pdf_ocr_pages}
                for page in snapshot.pdf_pages:
                    ocr_page = scanned.get(page.page)
                    if ocr_page is not None:
                        if allow_pdf_ocr:
                            for line in ocr_page.lines:
                                if line.state == "recognized" and line.confidence is not None and (
                                    line.confidence >= MIN_CONFIDENCE
                                ):
                                    fragments.append(Fragment(
                                        number, line.start, snapshot.text[line.start:line.end],
                                        masked_text=masked[line.start:line.end],
                                    ))
                                    number += 1
                        continue
                    section = source_fragments(
                        snapshot.text[page.start:page.end], first_number=number, first_offset=page.start,
                    )
                    fragments.extend(replace(fragment, masked_text=masked[
                        fragment.start:fragment.start + len(fragment.text)
                    ]) for fragment in section)
                    number += len(section)
            else:
                fragments.extend(source_fragments(snapshot.text, first_number=number))
                number += len(fragments)
            if fragments:
                documents.append(DocumentInput(snapshot, tuple(fragments)))
        return replace(self, documents=tuple(documents))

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


def safe_output(output: AnalysisOutput) -> bool:
    return all(text is None or text == redacted(text) for proposal in output.proposals for text in (
        proposal.title, proposal.benefit, proposal.counterargument, proposal.check, proposal.uncertainty,
        proposal.missing_evidence,
    ))


@dataclass(frozen=True)
class EvidenceFragment:
    start: int
    end: int
    quote: str
    document: int | None = None
    ocr: OCRReference | None = None


@dataclass(frozen=True)
class GroundedProposal:
    proposal: ProposalDraft
    fragments: tuple[EvidenceFragment, ...]


def source_fragments(body: str, *, first_number: int = 1, first_offset: int = 0) -> tuple[Fragment, ...]:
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
            fragments.append(Fragment(len(fragments) + first_number, first_offset + start, text))
        start = end
    return tuple(fragments)


def exact_fragment(
    quote: Quote,
    fragments: dict[int, tuple[int | None, Fragment, tuple[tuple[int, int], ...]]],
) -> EvidenceFragment:
    item = fragments.get(quote.fragment)
    if item is None or not quote.quote.strip():
        raise AnalysisInvalid("Unknown source fragment")
    document, fragment, protected = item
    offset = fragment.text.find(quote.quote)
    if offset < 0 or offset != fragment.text.rfind(quote.quote):
        raise AnalysisInvalid("Quotation must identify one exact span in the fragment")
    if fragment.masked_text is not None and fragment.masked_text[offset:offset+len(quote.quote)] != quote.quote:
        raise ProtectedText("Quotation overlaps a redacted span")
    start = fragment.start + offset
    end = start + len(quote.quote)
    if any(first < start < last or first < end < last for first, last in protected):
        raise AnalysisInvalid("Quotation cuts through an original number or link")
    return EvidenceFragment(start, end, fragment.text[offset:offset+len(quote.quote)], document, fragment.ocr)


def protected_spans(source: str) -> tuple[tuple[int, int], ...]:
    return tuple(match.span() for match in NUMBERS.finditer(source)) + tuple(
        (match.start(), match.start() + len(match.group().rstrip(".,;:!?"))) for match in LINKS.finditer(source)
    )


def verify_output(request: AnalysisInput, output: AnalysisOutput) -> tuple[GroundedProposal, ...]:
    source = request.source_text()
    inline_spans = protected_spans(source)
    # Generic sources may cite supported URLs. Credentials and local paths are
    # never evidence, including when only the value of an assignment is quoted.
    masked: dict[int | None, str] = {None: redacted(source, links=False)}
    fragments: dict[int, tuple[int | None, Fragment, tuple[tuple[int, int], ...]]] = {
        fragment.number: (None, fragment, inline_spans) for fragment in request.fragments
    }
    for ordinal, document in enumerate(request.documents, 1):
        masked[ordinal] = redacted(document.snapshot.text, links=False)
        document_spans = protected_spans(document.snapshot.text)
        fragments.update({
            fragment.number: (ordinal, fragment, document_spans) for fragment in document.fragments
        })
    fragments.update({
        fragment.number: (None, fragment, protected_spans(fragment.text))
        for fragment in request.ocr_fragments
    })
    available = {(item.id, item.revision) for item in request.projects}
    seen = set()
    proposals = []
    for proposal in output.proposals:
        target = proposal.project_id, proposal.project_revision
        if target not in available or target in seen:
            raise AnalysisInvalid("Unknown or duplicate confirmed project snapshot")
        seen.add(target)
        evidence = tuple(exact_fragment(item, fragments) for item in proposal.evidence)
        if any((redacted(item.quote, links=False) if item.ocr else masked[item.document][item.start:item.end])
               != item.quote for item in evidence):
            raise ProtectedText("Quotation overlaps a redacted span")
        if len(set(evidence)) != len(evidence):
            raise AnalysisInvalid("Duplicate source fragment")
        supported = "\n".join(item.quote for item in evidence)
        drafted = "\n".join((
            proposal.title, proposal.benefit, proposal.counterargument, proposal.check,
            proposal.uncertainty, proposal.missing_evidence or "",
        ))
        if "\0" in drafted:
            raise AnalysisInvalid("Invalid proposal text")
        if redacted(drafted, links=False) != drafted:
            raise ProtectedText("Protected proposal text")
        # Links and quantities in the proposal must come from its own evidence.
        stated_links = {link.rstrip(".,;:!?") for link in LINKS.findall(drafted)}
        supported_links = {link.rstrip(".,;:!?") for link in LINKS.findall(supported)} | {request.origin}
        if stated_links - supported_links:
            raise AnalysisInvalid("Unsupported link")
        if set(NUMBERS.findall(LINKS.sub("", drafted))) - set(NUMBERS.findall(LINKS.sub("", supported))):
            raise AnalysisInvalid("Unsupported quantity")
        proposals.append(GroundedProposal(proposal, evidence))
    return tuple(proposals)
