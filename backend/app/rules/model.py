"""What a bank document says about freezes, in a form that code can follow."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Proof = Literal["TRACE", "ACCOUNT_CHECK", "STATEMENT", "POLICE_REPORT"]

# A model read these numbers in a document, so they are checked before code follows them. The limits are
# checked here and not in the schema, because not every model provider accepts limits in a schema.


class FreezeTerms(BaseModel):
    """How one kind of freeze (permanent or temporary) is requested."""

    cite: str = Field(description="Id of the document that a request must name as its basis")
    proofs: list[Proof] = Field(description="Proof that every request needs, whatever the amount")
    police_report_above: int | None = Field(None, description="Requests ABOVE this amount also need a police report. Null if never")
    approval_above: int | None = Field(None, description="Amounts ABOVE this need an approval first. Null if never")
    max_per_request: int | None = Field(None, description="The most one request may freeze, when larger sums are split")
    single_request: bool = Field(False, description="True if a case may send only one request for an account")
    minutes: int | None = Field(None, description="How long a temporary freeze lasts")
    renewable: bool = Field(False, description="True if asking again extends a temporary freeze")
    confirm_proofs: list[Proof] = Field(default_factory=list, description="Proof needed to confirm a temporary freeze")
    confirm_police_report_above: int | None = Field(None, description="Confirming ABOVE this amount also needs a police report")

    @field_validator("cite")
    @classmethod
    def named(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must name a document")
        return value.strip()

    @field_validator("max_per_request", "minutes")
    @classmethod
    def positive(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("must be more than 0, or null")
        return value

    @field_validator("police_report_above", "approval_above", "confirm_police_report_above")
    @classmethod
    def not_negative(cls, value: int | None) -> int | None:
        if value is not None and value < 0:
            raise ValueError("must not be negative")
        return value


class Usual(BaseModel):
    account_type: str = Field(description="Upper case, such as STUDENT")
    monthly_in: int = Field(description="Usual total received in a month, in Taka")
    largest: int | None = Field(None, description="Usual largest payment, in Taka")


class NightDesk(BaseModel):
    starts: str = Field(description="24-hour HH:MM from which requests need the NIGHT channel")
    ends: str = Field(description="24-hour HH:MM until which requests need the NIGHT channel")

    @field_validator("starts", "ends")
    @classmethod
    def clock(cls, value: str) -> str:
        return datetime.strptime(value.strip(), "%H:%M").strftime("%H:%M")


class DocumentRule(BaseModel):
    """The freeze rules in one document. Empty when it has none."""

    sets_freeze_rules: bool = Field(
        description="True only if it says how fraud freezes are requested, confirmed or released, "
        "or changes the table of usual account activity"
    )
    permanent: FreezeTerms | None = None
    temporary: FreezeTerms | None = None
    release_proofs: list[Proof] = Field(default_factory=list)
    night_desk: NightDesk | None = None
    usual: list[Usual] = Field(default_factory=list)


class BankRule(BaseModel):
    """The rules of one bank in force now, put together from its documents."""

    bank: str
    permanent: FreezeTerms | None = None
    temporary: FreezeTerms | None = None
    release_proofs: list[Proof] = Field(default_factory=list)
    release_cite: str | None = None
    night_desk: NightDesk | None = None
    usual: dict[str, Usual] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)
    unread: list[str] = Field(default_factory=list)  # new documents that could not be read yet
