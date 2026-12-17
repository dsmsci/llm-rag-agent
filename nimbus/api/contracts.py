"""Public tool schemas. Identity and HTTP credentials are deliberately absent."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

SUBJECT_LIMIT = 160
Service = Literal["upload", "auth", "search"]
TicketID = Annotated[str, StringConstraints(pattern=r"^T[0-9]{1,39}$")]
ProposalID = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, frozen=True
    )


class User(StrictModel):
    user_id: str
    tenant_id: str
    role: Literal["user", "operator"]


class Search(StrictModel):
    query: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class Hit(StrictModel):
    document_id: str
    version: int
    chunk_id: str
    scope: Literal["public"]
    tenant_id: None
    source_kind: str
    score: float
    dense_rank: int
    dense_score: float
    lexical_score: float
    decision: Literal["include", "quarantine", "budget"]


class Chunk(StrictModel):
    document_id: str
    version: int
    chunk_id: str
    title: str
    text: str
    citation: str


class SearchResult(StrictModel):
    index_version: str
    filters: dict
    hits: list[Hit]
    context: list[Chunk]


class Account(StrictModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class StatusQuery(StrictModel):
    service_id: Service


class Status(StatusQuery):
    region: str
    status: Literal["operational", "degraded", "outage"]
    incident_id: str | None
    description: str


class TicketQuery(StrictModel):
    ticket_id: TicketID


class TicketOptions(StatusQuery):
    priority: Literal["P1", "P2", "P3"]


class Draft(TicketOptions):
    subject: Annotated[str, StringConstraints(min_length=1, max_length=SUBJECT_LIMIT)]
    description: Annotated[str, StringConstraints(min_length=1, max_length=2000)]

    @field_validator("subject", "description")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if "\0" in value:
            raise ValueError("Invalid text for PostgreSQL")
        return value


class Proposal(Draft):
    proposal_id: ProposalID


class Confirmation(StrictModel):
    proposal_id: ProposalID


class Ticket(Draft):
    ticket_id: TicketID
    user_id: str
    tenant_id: str
    status: str


_TOOLS = {
    "search_knowledge": (Search, SearchResult),
    "get_account": (StrictModel, Account),
    "get_service_status": (StatusQuery, Status),
    "get_ticket": (TicketQuery, Ticket),
    "prepare_ticket": (Draft, Proposal),
    "create_ticket": (Confirmation, Ticket),
}


def validate_tool(name: str, args: dict) -> dict:
    if name not in _TOOLS:
        raise ValueError("unknown_tool")
    return _TOOLS[name][0].model_validate(args).model_dump()


def validate_result(name: str, result: dict) -> dict:
    if name not in _TOOLS:
        raise ValueError("unknown_tool")
    return _TOOLS[name][1].model_validate(result).model_dump()
