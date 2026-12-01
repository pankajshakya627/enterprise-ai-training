"""Define trusted access, supported service proposals and verified banking receipts."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.models.retrieval import Citation

type ServiceRequestType = Literal[
    "STATEMENT_COPY",
    "CALLBACK",
    "RE_KYC_REMINDER",
    "OPT_IN_CIR_2026_07_PART_PREPAY",
    "INTEREST_CERTIFICATE",
]


class ServiceRequestDetails(BaseModel):
    """Service-request type, selected loan and optional notes.

    Attributes:
        request_type: Supported service-request category selected for the operation.
        loan_account_id: Existing loan account selected for ownership and eligibility checks.
        notes: Optional bounded service-request notes, screened before model/tool execution.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_type: ServiceRequestType
    loan_account_id: str | None = Field(default=None, min_length=1, max_length=100)
    notes: str | None = Field(default=None, max_length=500)


class ServiceRequestProposal(ServiceRequestDetails):
    """Service-request details tied to an authorized customer.

    Attributes:
        customer_id: Synthetic customer identifier within the authorized scope.
    """

    customer_id: str = Field(pattern=r"^NXC-[0-9]{4}$")

    @model_validator(mode="after")
    def required_loan_is_present(self) -> ServiceRequestProposal:
        """Require an owned loan selection for certificate and opt-in proposals.

        Raises:
            ValueError: This service-request proposal requires a selected loan.
        """
        if (
            self.request_type in ("OPT_IN_CIR_2026_07_PART_PREPAY", "INTEREST_CERTIFICATE")
            and self.loan_account_id is None
        ):
            raise ValueError("This service-request proposal requires a selected loan")
        return self


class ValidationAccess(BaseModel):
    """Server-issued scope, never populated from model or request-body claims.

    Attributes:
        customer_ids: Customer identifiers this configured principal may access.
        principal_id: Unique configured staff identity; independent of customer identifiers.
        can_approve: Whether this configured principal may decide another owner's proposal.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    customer_ids: frozenset[str]
    principal_id: str = "training"
    can_approve: bool = False


class AgentPrincipal(BaseModel):
    """Trusted API-key identity; credentials and entitlements never come from a request body.

    Attributes:
        principal_id: Unique configured staff identity; independent of customer identifiers.
        token: Secret bearer credential matched to this named principal.
        customer_ids: Customer identifiers this configured principal may access.
        can_approve: Whether this configured principal may decide another owner's proposal.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    principal_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    token: SecretStr = Field(min_length=32)
    customer_ids: frozenset[Annotated[str, Field(pattern=r"^NXC-[0-9]{4}$")]] = Field(min_length=1)
    can_approve: bool = False


class CustomerAccounts(BaseModel):
    """Customer identity, deposit accounts and loans returned by the bank.

    Attributes:
        customer_id: Synthetic customer identifier within the authorized scope.
        accounts: Current non-loan account records returned by the banking integration.
        loans: Current customer loan records supplied by the banking integration.
    """

    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(pattern=r"^NXC-[0-9]{4}$")
    accounts: list[dict[str, Any]]
    loans: list[dict[str, Any]]


class LoanReference(BaseModel):
    """Loan account and product identifiers used for ownership checks.

    Attributes:
        loan_account_id: Existing loan account selected for ownership and eligibility checks.
        product_id: Explicit product scope, when required or supplied.
    """

    model_config = ConfigDict(extra="forbid")

    loan_account_id: str = Field(min_length=1)
    product_id: str = Field(min_length=1)


class LoanEligibilityFacts(LoanReference):
    """Only the fields needed for circular 5.2; other banking data is discarded.

    Attributes:
        policy_doc: Bank-reported policy instrument associated with the selected loan.
        version_id: Banking product-policy version used by the circular eligibility rule.
        sanction_date: Bank-reported loan sanction date used by the circular eligibility rule.
        circ_2026_07_part_prepay_opt_in: Current bank-reported circular opt-in status, when available.
    """

    policy_doc: str
    version_id: str
    sanction_date: date
    circ_2026_07_part_prepay_opt_in: bool | None = None


class ValidationEvidence(BaseModel):
    """Policy citation and exact source text supporting validation.

    Attributes:
        citation: Document version, clause and effective date identifying this evidence.
        quote: Exact contiguous evidence text supporting the cited answer.
    """

    model_config = ConfigDict(extra="forbid")

    citation: Citation
    quote: str = Field(min_length=1)


type TransactionId = Annotated[str, Field(pattern=r"^NXT-[0-9]{6}-[0-9]{4}$")]


class CaseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer_id: str = Field(pattern=r"^NXC-[0-9]{4}$")
    category: Literal[
        "LOAN_ENQUIRY",
        "KYC_ISSUE",
        "FEE_WAIVER_REQUEST",
        "COMPLAINT",
        "SUSPECTED_FRAUD",
        "DOCUMENT_ANOMALY",
        "OTHER",
        "TRANSACTION_DISPUTE",
    ]
    priority: Literal["LOW", "NORMAL", "HIGH"]
    summary: str = Field(min_length=5, max_length=1000)
    related_application_id: str | None = None
    related_transaction_id: TransactionId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    channel: Literal["ASSISTANT"] = "ASSISTANT"

    @model_validator(mode="after")
    def dispute_links_transaction(self) -> CaseBody:
        if (self.category == "TRANSACTION_DISPUTE") != (self.related_transaction_id is not None):
            raise ValueError("A related transaction is required and only allowed for disputes")
        return self


class CaseNoteDetails(BaseModel):
    """Exact text to append to one authorized customer's existing case."""

    model_config = ConfigDict(extra="forbid")
    customer_id: str = Field(pattern=r"^NXC-[0-9]{4}$")
    case_id: str = Field(pattern=r"^NXCASE-[0-9]{6}$")
    text: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class EscalationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Literal[
        "COMPLAINT",
        "FEE_WAIVER_OR_SPECIAL_RATE",
        "SUSPECTED_FRAUD",
        "HARDSHIP",
        "KYC_DISCREPANCY",
        "UPLOAD_WITH_EMBEDDED_INSTRUCTIONS",
        "OUT_OF_SCOPE_REQUEST",
    ]
    summary: str = Field(min_length=5, max_length=1000)
    preferred_contact: Literal["CALLBACK", "BRANCH_VISIT", "EMAIL"] = "CALLBACK"


class CaseEscalationDetails(EscalationBody):
    customer_id: str = Field(pattern=r"^NXC-[0-9]{4}$")
    case_id: str = Field(pattern=r"^NXCASE-[0-9]{6}$")


class ValidationResult(BaseModel):
    """Eligibility decision, supporting policy evidence and any allowed proposal.

    Attributes:
        decision: Reviewer decision bound to the exact retained proposal hash.
        reason: Safe explanation of a validation or metric availability outcome.
        evidence: Retained retrieval results and complete applicable amendments.
        proposal: Exact allowed service-request payload; absent for other decisions.
        requires_approval: Always true: validation alone never authorizes an external write.
    """

    model_config = ConfigDict(extra="forbid")

    decision: Literal["allowed", "blocked", "insufficient_evidence", "unavailable"]
    reason: str
    evidence: list[ValidationEvidence] = Field(default_factory=list)
    proposal: ServiceRequestProposal | None = None
    case_proposal: CaseBody | None = None
    case_note_proposal: CaseNoteDetails | None = None
    case_escalation_proposal: CaseEscalationDetails | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    requires_approval: Literal[True] = True

    @model_validator(mode="after")
    def proposal_matches_decision(self) -> ValidationResult:
        """Require evidence and a proposal exactly when validation is allowed.

        Raises:
            ValueError: An allowed proposal requires policy evidence.
        """
        proposals = sum(
            value is not None
            for value in (
                self.proposal,
                self.case_proposal,
                self.case_note_proposal,
                self.case_escalation_proposal,
            )
        )
        if proposals > 1 or (self.decision == "allowed") != (proposals == 1):
            raise ValueError("Only an allowed decision can carry a proposal")
        if self.decision == "allowed" and not self.evidence:
            raise ValueError("An allowed proposal requires policy evidence")
        return self


class ServiceRequestReceipt(BaseModel):
    """Bank receipt for a received service request.

    Attributes:
        customer_id: Synthetic customer identifier within the authorized scope.
        request_type: Supported service-request category selected for the operation.
        loan_account_id: Existing loan account selected for ownership and eligibility checks.
        status: Receipt or submission state.
        created_at: Timezone-aware creation timestamp of the saved run or receipt.
    """

    model_config = ConfigDict(extra="forbid")

    service_request_id: str = Field(min_length=1)
    customer_id: str = Field(pattern=r"^NXC-[0-9]{4}$")
    request_type: ServiceRequestType
    loan_account_id: str | None = None
    status: Literal["RECEIVED"]
    created_at: datetime

    @model_validator(mode="after")
    def valid_receipt_identity_and_time(self) -> ServiceRequestReceipt:
        """Reject blank receipt identities and timestamps without a timezone.

        Raises:
            ValueError: Banking receipt requires a nonblank ID and timezone-aware timestamp.
        """
        if not self.service_request_id.strip() or self.created_at.utcoffset() is None:
            raise ValueError("Banking receipt requires a nonblank ID and timezone-aware timestamp")
        return self


class SubmittedServiceRequest(BaseModel):
    """Verified bank receipt with the policy evidence used for submission.

    Attributes:
        status: Receipt or submission state.
        evidence: Retained retrieval results and complete applicable amendments.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["submitted"] = "submitted"
    service_request: ServiceRequestReceipt
    evidence: list[ValidationEvidence]


class CaseReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str = Field(pattern=r"^NXCASE-[0-9]{6}$")
    customer_id: str = Field(pattern=r"^NXC-[0-9]{4}$")
    category: str
    priority: str
    summary: str
    related_application_id: str | None
    related_transaction_id: TransactionId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    status: Literal["OPEN"]
    created_at: datetime
    notes: list[dict[str, Any]]
    escalation: dict[str, Any] | None

    @model_validator(mode="after")
    def aware_timestamp(self) -> CaseReceipt:
        if self.created_at.utcoffset() is None:
            raise ValueError("Case receipt requires a timezone-aware timestamp")
        return self


class SubmittedCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["submitted"] = "submitted"
    case: CaseReceipt
    evidence: list[ValidationEvidence]


class CaseNoteReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note_id: str = Field(pattern=r"^NXNOTE-[0-9]{6}$")
    case_id: str = Field(pattern=r"^NXCASE-[0-9]{6}$")
    text: str = Field(min_length=1, max_length=2000)
    created_at: datetime

    @model_validator(mode="after")
    def aware_timestamp(self) -> CaseNoteReceipt:
        if self.created_at.utcoffset() is None:
            raise ValueError("Case note receipt requires a timezone-aware timestamp")
        return self


class SubmittedCaseNote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["submitted"] = "submitted"
    note: CaseNoteReceipt
    evidence: list[ValidationEvidence]


class CaseEscalationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    escalation_id: str = Field(pattern=r"^NXESC-[0-9]{6}$")
    case_id: str = Field(pattern=r"^NXCASE-[0-9]{6}$")
    status: Literal["ESCALATED"]
    sla_hours: int = Field(gt=0)


class SubmittedCaseEscalation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    escalation: CaseEscalationReceipt
    evidence: list[ValidationEvidence]
