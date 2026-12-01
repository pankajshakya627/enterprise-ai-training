"""Submit only the exact authorized and reviewed case proposal."""

from __future__ import annotations

import httpx
from ddtrace import tracer

from app.models.agent import AgentRequest
from app.models.validation import (
    CaseEscalationReceipt,
    CaseNoteReceipt,
    CaseReceipt,
    SubmittedCase,
    SubmittedCaseEscalation,
    SubmittedCaseNote,
    ValidationAccess,
    ValidationResult,
)


@tracer.wrap(name="case.submit", resource="createCase")
async def submit_case(
    request: AgentRequest,
    validation: ValidationResult,
    client: httpx.AsyncClient,
    access: ValidationAccess,
    idempotency_key: str,
) -> SubmittedCase:
    proposal = request.case_details
    if (
        proposal is None
        or request.action != "createCase"
        or request.customer_id not in access.customer_ids
        or proposal.customer_id != request.customer_id
        or validation.decision != "allowed"
        or validation.case_proposal != proposal
    ):
        raise ValueError("Submission requires an authorized, exact validated case")
    response = await client.post(
        "v1/cases",
        json=proposal.model_dump(mode="json"),
        headers={"Idempotency-Key": idempotency_key},
    )
    response.raise_for_status()
    receipt = CaseReceipt.model_validate_json(response.content, strict=True)
    if any(
        getattr(receipt, field) != getattr(proposal, field)
        for field in (
            "customer_id",
            "category",
            "priority",
            "summary",
            "related_application_id",
            "related_transaction_id",
        )
    ):
        raise ValueError("Banking case receipt differs from the approved proposal")
    return SubmittedCase(case=receipt, evidence=validation.evidence)


async def require_owned_case(client: httpx.AsyncClient, customer_id: str, case_id: str) -> None:
    """Check case ownership without treating existing case content as instructions."""
    response = await client.get(f"v1/cases/{case_id}", params={"customer_id": customer_id})
    response.raise_for_status()
    case = response.json()
    if (
        not isinstance(case, dict)
        or case.get("case_id") != case_id
        or case.get("customer_id") != customer_id
    ):
        raise ValueError("Case ownership could not be confirmed")


@tracer.wrap(name="case.note.submit", resource="addCaseNote")
async def submit_case_note(
    request: AgentRequest,
    validation: ValidationResult,
    client: httpx.AsyncClient,
    access: ValidationAccess,
    idempotency_key: str,
) -> SubmittedCaseNote:
    """Append only the reviewed text, rechecking ownership and retaining the same operation key."""
    proposal = request.case_note_details
    if (
        proposal is None
        or request.action != "addCaseNote"
        or request.customer_id not in access.customer_ids
        or proposal.customer_id != request.customer_id
        or validation.decision != "allowed"
        or validation.case_note_proposal != proposal
        or request.case_details is not None
        or request.case_escalation_details is not None
        or request.action_details is not None
        or request.transactions is not None
        or request.customer_read is not None
    ):
        raise ValueError("Submission requires an authorized, exact validated case note")
    await require_owned_case(client, proposal.customer_id, proposal.case_id)
    response = await client.post(
        f"v1/cases/{proposal.case_id}/notes",
        params={"customer_id": proposal.customer_id},
        json={"text": proposal.text},
        headers={"Idempotency-Key": idempotency_key},
    )
    response.raise_for_status()
    receipt = CaseNoteReceipt.model_validate_json(response.content, strict=True)
    if receipt.case_id != proposal.case_id or receipt.text != proposal.text:
        raise ValueError("Banking note receipt differs from the approved proposal")
    return SubmittedCaseNote(note=receipt, evidence=validation.evidence)


@tracer.wrap(name="case.escalation.submit", resource="escalateCase")
async def submit_case_escalation(
    request: AgentRequest,
    validation: ValidationResult,
    client: httpx.AsyncClient,
    access: ValidationAccess,
    idempotency_key: str,
) -> SubmittedCaseEscalation:
    proposal = request.case_escalation_details
    if (
        proposal is None
        or request.action != "escalateCase"
        or request.customer_id not in access.customer_ids
        or proposal.customer_id != request.customer_id
        or validation.decision != "allowed"
        or validation.case_escalation_proposal != proposal
        or any(
            item is not None
            for item in (
                request.case_details,
                request.action_details,
                request.case_note_details,
                request.transactions,
                request.customer_read,
            )
        )
    ):
        raise ValueError("Submission requires an authorized, exact validated case escalation")
    await require_owned_case(client, proposal.customer_id, proposal.case_id)
    response = await client.post(
        f"v1/cases/{proposal.case_id}/escalations",
        params={"customer_id": proposal.customer_id},
        json=proposal.model_dump(mode="json", exclude={"customer_id", "case_id"}),
        headers={"Idempotency-Key": idempotency_key},
    )
    response.raise_for_status()
    receipt = CaseEscalationReceipt.model_validate_json(response.content, strict=True)
    if receipt.case_id != proposal.case_id:
        raise ValueError("Banking escalation receipt differs from the approved case")
    return SubmittedCaseEscalation(escalation=receipt, evidence=validation.evidence)
