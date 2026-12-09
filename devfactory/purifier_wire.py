"""Validation models for the Purifier wire versions supported by this driver."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from datetime import datetime


def unique(values):
    if len(set(values)) != len(values):
        raise ValueError("duplicate IDs")
    return values


def timestamp(value):
    datetime.fromisoformat(value)
    return value


Text = Annotated[str, Field(min_length=1)]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Date = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z$"),
                 AfterValidator(timestamp)]
ItemId = Annotated[str, Field(pattern=r"^ITEM-[0-9]{3,}$")]
QuestionId = Annotated[str, Field(pattern=r"^Q-[0-9]+$")]
BlockerId = Annotated[str, Field(pattern=r"^B-[A-Z0-9-]+$")]
PrerequisiteId = Annotated[str, Field(pattern=r"^PRE-[0-9]{3,}$")]
ClarificationId = Annotated[str, Field(pattern=r"^CLAR-[0-9]{3,}$")]
DecisionId = Annotated[str, Field(pattern=r"^DEC-[A-Z0-9-]+$")]
ReplanId = Annotated[str, Field(pattern=r"^RSR-[A-Za-z0-9-]+$")]
Positive = Annotated[int, Field(ge=1)]
Items = Annotated[list[ItemId], AfterValidator(unique)]
Authority = Literal["po", "pm", "tlm", "designer"]


class Wire(BaseModel):
    # Optional wire fields can be omitted. An explicit null still fails a non-nullable type.
    model_config = ConfigDict(extra="forbid", strict=True)


class Story(Wire):
    key: Text
    id: Text


class AnalysisStory(Story):
    title: Text


class Selection(Wire):
    fields: list[Text]
    epic_fields: list[Text]
    comment_authors: list[Text]
    attachment_ids: list[Text]


class SourceDigest(Wire):
    id: Text
    digest: Sha


class SourceSnapshot(Wire):
    scheme: Literal["jira-source-snapshot/1"]
    story: Text
    selection: Selection
    sources: list[SourceDigest]
    digest: Sha


class Readiness(Wire):
    verdict: Literal["READY", "NOT_READY"]
    reasons: list[Text]


class ProductAuthority(Wire):
    account_id: Text
    authority: Authority


class SourceRef(Wire):
    source: Text
    anchor: str = Field(default=None)


class Requirement(Wire):
    id: ItemId
    type: Text
    description: Text
    actor: Text | None
    surface: Text
    expected_outcome: Text
    priority: Text
    change_kind: Text
    extracted_from: Literal["ac", "description", "comment", "attachment"]
    sources: list[SourceRef] = Field(min_length=1)


class Question(Wire):
    id: QuestionId
    question: Text
    why: Text
    affected_requirements: Items
    status: Literal["open", "answered"]
    answered_by: ClarificationId = Field(default=None)


class Prerequisite(Wire):
    id: PrerequisiteId
    kind: Literal["implementation_dependency", "other"]
    statement: Text
    dependency: Text = Field(default=None)
    status: Literal["unavailable", "available"]
    blocks_requirements: Items
    question_id: QuestionId = Field(default=None)
    declared_by: Literal["developer"]


class Blocker(Wire):
    id: BlockerId
    kind: Literal["requirement_issue", "open_question", "implementation_prerequisite"]
    title: Text
    description: Text
    affected_requirements: Items
    question_id: QuestionId = Field(default=None)
    prerequisite_id: PrerequisiteId = Field(default=None)
    status: Literal["open", "resolved"]
    resolved_by: ClarificationId = Field(default=None)


class Supersedes(Wire):
    kind: Literal["decision", "requirement"]
    id: Text


class Clarification(Wire):
    id: ClarificationId
    authority: Authority
    author_account_id: Text
    statement: Text
    question_id: QuestionId = Field(default=None)
    affected_requirements: Items = Field(min_length=1)
    supersedes: list[Supersedes]
    sources: list[SourceRef] = Field(min_length=1)


class DecisionEvent(Wire):
    event: Literal["adopted", "superseded"]
    by: Text


class Decision(Wire):
    id: DecisionId
    protocol: Literal["developer_compromise"]
    question_id: QuestionId = Field(default=None)
    blocker_id: BlockerId = Field(default=None)
    affected_requirements: Items
    decision: Text
    status: Literal["active", "superseded"]
    superseded_by: ClarificationId = Field(default=None)
    history: list[DecisionEvent] = Field(min_length=1)


class Analysis(Wire):
    format: Literal["purifier-full-analysis/1"]
    story: AnalysisStory
    analyzed_at: Date
    source_snapshot: SourceSnapshot
    requirements_readiness: Readiness
    authorities: list[ProductAuthority]
    requirements: list[Requirement]
    questions: list[Question]
    prerequisites: list[Prerequisite]
    blockers: list[Blocker]
    clarifications: list[Clarification]
    decisions: list[Decision]


class AnalysisBinding(Wire):
    format: Literal["purifier-full-analysis/1"]
    sha256: Sha


class AdoptedAgainst(Wire):
    analysis_sha256: Sha
    analyzed_at: Date


class Developer(Wire):
    account_id: Text
    display_name: Text


class Adoption(Wire):
    authority: Literal["developer"]
    adopted_by: Developer
    adopted_at: Date
    statement: Text
    adopted_against: AdoptedAgainst


class Rebinding(Wire):
    from_analysis_sha256: Sha
    confirmed_at: Date
    compared_ids: Annotated[list[Text], AfterValidator(unique)] = Field(min_length=1)


class Change(Wire):
    blocker_ids: Annotated[list[BlockerId], AfterValidator(unique)] = Field(min_length=1)
    requirement_ids: Items = Field(min_length=1)
    question_ids: Annotated[list[QuestionId], AfterValidator(unique)]
    remaining_dependency: Text = Field(default=None)


class Replace(Change):
    action: Literal["replace"]
    implement: Text
    expected_outcome: Text


class Postpone(Change):
    action: Literal["postpone"]
    postponed: Text


class Replan(Wire):
    format: Literal["run-scope-replan/2"]
    story: Text
    id: ReplanId
    analysis: AnalysisBinding
    adoption: Adoption
    rebinding: Rebinding = Field(default=None)
    changes: list[Annotated[Replace | Postpone, Field(discriminator="action")]] = Field(min_length=1)


class Attachment(Wire):
    attachment_id: Annotated[str, Field(pattern=r"^[0-9]+$")]
    filename: Text
    size: Positive
    sha256: Sha


class AnalysisAttachment(Attachment):
    format: Literal["purifier-full-analysis/1"]


class ReplanAttachment(Attachment):
    id: ReplanId
    format: Literal["run-scope-replan/2"]


class Withdrawal(Wire):
    id: ReplanId
    revision: Positive
    reason: Text
    changed_sources: Annotated[list[Text], AfterValidator(unique)]
    changed_ids: Annotated[list[Text], AfterValidator(unique)]


class Publication(Wire):
    format: Literal["purifier-publication/1"]
    story: Story
    revision: Positive
    published_at: Date
    analysis: AnalysisAttachment
    replan: ReplanAttachment | Literal["none"]
    withdrawn_replan: Withdrawal = Field(default=None)
