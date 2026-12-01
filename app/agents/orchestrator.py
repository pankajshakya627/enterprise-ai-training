"""Build the agent graph: classify, retrieve, validate, review and execute.

Node names, state keys and model import paths are retained for saved-run compatibility."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import TypedDict

from langchain_core.runnables import Runnable
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from pydantic import ValidationError

from app.agents.guardrails import unsafe_input
from app.models.agent import AgentRequest, AgentResponse, IntentDecision, MissingField
from app.models.agent_run import ApprovalDecision, proposal_digest
from app.models.answer import AnswerResponse
from app.models.retrieval import RetrieveRequest, RetrieveResponse
from app.models.validation import (
    CaseBody,
    CaseEscalationDetails,
    ServiceRequestDetails,
    SubmittedCase,
    SubmittedCaseEscalation,
    SubmittedCaseNote,
    SubmittedServiceRequest,
    ValidationAccess,
    ValidationResult,
)

_CASE_SUMMARY = re.compile(
    r"(?:^|[.!?]\s+)[ \t]*summary[ \t]*:[ \t]*(?P<summary>.*?)(?=\r?\nClarification:|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_CASE_APPROVAL_INSTRUCTION = re.compile(
    r"(?:^|(?<=[.!?])\s+|\r?\n)[ \t]*(?:please\s+)?(?:obtain|get|ask for|request)\s+"
    r"(?:(?:reviewer|human)\s+)?approval\s+before\s+(?:submitting|submission)[.!]?\s*\Z",
    re.IGNORECASE,
)


class AgentState(TypedDict, total=False):
    """Shared graph state retained between routing, retrieval, review and execution.

    Attributes:
        decision: Reviewer decision bound to the exact retained proposal hash.
        policy_request: Resolved retrieval query and policy-date/product scope.
        retrieved: Retained policy evidence and timings carried between graph nodes.
        validation: Retained policy and banking validation for the exact proposed action.
        response: Validated answer or workflow result retained for rendering.
        idempotency_key: Persisted operation key reused for the unchanged banking submission.
        proposal_hash: Canonical fingerprint binding request, proposal and retained evidence.
        approved_hash: Fingerprint accepted by the distinct authorized reviewer.
    """

    request: AgentRequest
    decision: IntentDecision
    policy_request: RetrieveRequest
    retrieved: RetrieveResponse
    validation: ValidationResult
    response: AgentResponse
    idempotency_key: str
    proposal_hash: str
    approved_hash: str


def _validation_response(result: ValidationResult) -> AgentResponse:
    """Map initial and refreshed validation to the same public workflow response."""
    return AgentResponse(
        intent="supported_action",
        status="validated" if result.decision == "allowed" else result.decision,
        message=result.reason,
        validation=result,
    )


def build_agent_graph(
    classifier: Runnable[AgentRequest, IntentDecision],
    retriever: Runnable[RetrieveRequest, RetrieveResponse],
    answerer: Callable[[RetrieveRequest, RetrieveResponse], Awaitable[AnswerResponse]],
    *,
    validator: Callable[[AgentRequest, RetrieveResponse], Awaitable[ValidationResult]]
    | None = None,
    access: ValidationAccess | None = None,
    actioner: Callable[
        [AgentRequest, ValidationResult, str],
        Awaitable[
            SubmittedServiceRequest | SubmittedCase | SubmittedCaseNote | SubmittedCaseEscalation
        ],
    ]
    | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    customer_reader: Callable[[AgentRequest], Awaitable[AgentResponse]] | None = None,
) -> CompiledStateGraph:
    """Reuse the policy path; optionally pause and execute an approved service request.

    Args:
        classifier: Runnable producing a structured intent decision from request scope.
        retriever: Runnable returning scoped policy evidence for the request.
        answerer: Coroutine generating a grounded answer from retained evidence.
        validator: Optional coroutine checking policy and current customer facts.
        access: Server-issued principal identity, customer entitlements and review permission.
        actioner: Optional execution callback for an exactly approved service proposal.
        checkpointer: Durable graph checkpoint store required for human-reviewed actions.

    Returns:
        Compiled graph preserving the durable node names and state contract.

    Raises:
        ValueError: Actions require a validator and durable workflow checkpointing.

    Example:
        graph = build_agent_graph(classifier, retriever, answerer)
    """
    if actioner is not None and (checkpointer is None or validator is None):
        raise ValueError("Actions require a validator and durable workflow checkpointing")

    async def orchestrator(state: AgentState) -> AgentState:
        """Classify a screened request and resolve missing or conflicting explicit scope."""
        request = state["request"]
        if unsafe_input(request):
            return {
                "decision": IntentDecision(
                    intent="forbidden",
                    product_id=None,
                    as_of=None,
                    customer_id=None,
                    action=None,
                    product_required=False,
                    missing_fields=[],
                )
            }
        customer_ids = set(re.findall(r"\bNXC-[0-9]{4}\b", request.query))
        if request.customer_id is None and len(customer_ids) == 1:
            request = request.model_copy(update={"customer_id": next(iter(customer_ids))})
        decision = IntentDecision.model_validate(await classifier.ainvoke(request))
        if decision.intent == "forbidden":
            return {"decision": decision}
        missing = [
            field
            for field in decision.missing_fields
            if field != "customer_id" or request.customer_id is None
        ]
        if len(customer_ids) > 1 or (customer_ids and request.customer_id not in customer_ids):
            missing.append("customer_id")
        updates = {}
        scope_fields: tuple[MissingField, ...] = ("product_id", "as_of", "customer_id", "action")
        for field in scope_fields:
            explicit, extracted = getattr(request, field), getattr(decision, field)
            if explicit is not None and extracted is not None and explicit != extracted:
                missing.append(field)
            updates[field] = explicit if explicit is not None else extracted
        if updates["as_of"] is None:
            updates["as_of"] = request.default_as_of
        details = request.action_details
        if decision.request_type is not None:
            if details is not None and details.request_type != decision.request_type:
                missing.append("action_details")
            elif details is None:
                details = ServiceRequestDetails(request_type=decision.request_type)
        if details is not None and decision.loan_account_id is not None:
            if (
                details.loan_account_id is not None
                and details.loan_account_id != decision.loan_account_id
            ):
                missing.append("action_details")
            else:
                details = details.model_copy(update={"loan_account_id": decision.loan_account_id})
        updates["action_details"] = details
        for field in (
            "case_details",
            "case_note_details",
            "case_escalation_details",
            "transactions",
            "customer_read",
        ):
            supplied, extracted = getattr(request, field), getattr(decision, field)
            if supplied is not None and extracted is not None and supplied != extracted:
                missing.append(field)
            updates[field] = supplied if supplied is not None else extracted
        for field, action_name, schema in (
            ("case_details", "createCase", CaseBody),
            ("case_escalation_details", "escalateCase", CaseEscalationDetails),
        ):
            if updates["action"] != action_name or getattr(request, field) is not None:
                continue
            summary = _CASE_SUMMARY.search(request.query)
            extracted_details = getattr(decision, field)
            if summary is not None and extracted_details is not None:
                text = _CASE_APPROVAL_INSTRUCTION.sub("", summary["summary"]).strip()
                try:
                    updates[field] = schema.model_validate(
                        {**extracted_details.model_dump(), "summary": text}
                    )
                except ValidationError:
                    missing.append(field)
        # The saved proposal binds the resolved date independently of the workspace fallback.
        resolved = AgentRequest.model_validate(
            {**request.model_dump(), **updates, "default_as_of": None}
        )
        if (
            sum(
                value is not None
                for value in (
                    resolved.case_details,
                    resolved.case_note_details,
                    resolved.case_escalation_details,
                    resolved.action_details,
                )
            )
            > 1
            or (resolved.transactions is not None and resolved.action is not None)
            or (
                resolved.customer_read is not None
                and any(
                    value is not None
                    for value in (
                        resolved.transactions,
                        resolved.action,
                        resolved.case_details,
                        resolved.case_note_details,
                        resolved.case_escalation_details,
                        resolved.action_details,
                    )
                )
            )
        ):
            missing.append("question")
        if (
            decision.intent == "customer_context"
            and resolved.action == "createServiceRequest"
            and resolved.action_details is not None
        ):
            decision = decision.model_copy(update={"intent": "supported_action"})
        if decision.intent == "policy_question":
            if resolved.as_of is None:
                missing.append("as_of")
            if decision.product_required and resolved.product_id is None:
                missing.append("product_id")
        if (
            decision.intent in ("customer_context", "supported_action")
            and resolved.customer_id is None
        ):
            missing.append("customer_id")
        if decision.intent == "supported_action" and resolved.action is None:
            missing.append("action")
        if (
            decision.intent == "supported_action"
            and resolved.action == "createCase"
            and validator is not None
            and resolved.action_details is None
        ):
            if resolved.as_of is None:
                missing.append("as_of")
            if resolved.case_details is None:
                missing.append("case_details")
            elif resolved.case_details.category == "TRANSACTION_DISPUTE":
                transactions = set(re.findall(r"\bNXT-[0-9]{6}-[0-9]{4}\b", request.query))
                linked = resolved.case_details.related_transaction_id
                if len(transactions) > 1 or (
                    (transactions or request.case_details is None) and linked not in transactions
                ):
                    missing.append("case_details")
        if decision.intent == "supported_action" and resolved.action == "addCaseNote":
            if resolved.as_of is None:
                missing.append("as_of")
            identifiers = set(re.findall(r"\bNXCASE-[0-9]{6}\b", request.query))
            if (
                resolved.case_note_details is None
                or len(identifiers) > 1
                or (identifiers and resolved.case_note_details.case_id not in identifiers)
            ):
                missing.append("case_note_details")
        if (
            decision.intent == "supported_action"
            and resolved.action == "escalateCase"
            and validator is not None
        ):
            if resolved.as_of is None:
                missing.append("as_of")
            case_ids = set(re.findall(r"\bNXCASE-[0-9]{6}\b", request.query))
            escalation = resolved.case_escalation_details
            if (
                escalation is None
                or len(case_ids) > 1
                or (
                    (case_ids or request.case_escalation_details is None)
                    and escalation.case_id not in case_ids
                )
            ):
                missing.append("case_escalation_details")
        if (
            decision.intent == "supported_action"
            and resolved.action == "createServiceRequest"
            and validator is not None
        ):
            if resolved.as_of is None:
                missing.append("as_of")
            if resolved.action_details is None or (
                resolved.action_details.request_type
                in ("OPT_IN_CIR_2026_07_PART_PREPAY", "INTEREST_CERTIFICATE")
                and resolved.action_details.loan_account_id is None
            ):
                missing.append("action_details")
            if (
                resolved.action_details is not None
                and resolved.action_details.request_type == "OPT_IN_CIR_2026_07_PART_PREPAY"
                and resolved.product_id is None
            ):
                missing.append("product_id")
        if (
            decision.intent == "missing_information"
            and resolved.customer_read is not None
            and not missing
        ):
            decision = decision.model_copy(update={"intent": "customer_context"})
        if decision.intent == "missing_information" and not missing:
            missing.append("question")
        if missing:
            decision = decision.model_copy(
                update={
                    "intent": "missing_information",
                    "missing_fields": list(dict.fromkeys(missing)),
                }
            )
        return {"request": resolved, "decision": decision}

    async def retrieve(state: AgentState) -> AgentState:
        """Retrieve scoped policy evidence through the configured retrieval integration."""
        request = RetrieveRequest.model_validate(
            state["request"].model_dump(include=set(RetrieveRequest.model_fields))
        )
        if state["decision"].intent == "supported_action":
            details = state["request"].action_details
            opt_in = (
                details is not None and details.request_type == "OPT_IN_CIR_2026_07_PART_PREPAY"
            )
            request = request.model_copy(
                update={
                    "query": (
                        "CIR-2026-07 clause 5.2 existing NexaHome borrowers prepayment opt-in"
                        if opt_in
                        else "POL-OPS-001 clause 6.1 when to escalate to a human officer"
                        if state["request"].action == "escalateCase"
                        else "POL-OPS-001 clause 5.1 permitted advisory assistant service requests"
                    ),
                    # Operations policy is bank-wide; the selected product stays in AgentRequest.
                    "product_id": request.product_id if opt_in else None,
                }
            )
        return {"policy_request": request, "retrieved": await retriever.ainvoke(request)}

    async def grounded_answer(state: AgentState) -> AgentState:
        """Generate the policy-answer branch from evidence already retained in graph state."""
        answer = await answerer(state["policy_request"], state["retrieved"])
        return {
            "response": AgentResponse(
                intent="policy_question", status=answer.status, message=answer.answer, answer=answer
            )
        }

    def clarify(state: AgentState) -> AgentState:
        """Ask for unresolved scope and suggest supported options without choosing for the user."""
        labels: dict[MissingField, str] = {
            "product_id": "the product",
            "as_of": "the policy lookup date (YYYY-MM-DD)",
            "customer_id": "the customer ID (NXC-0000)",
            "action": "the requested action",
            "action_details": "the required action details",
            "question": "the specific question or request",
            "case_details": "the case category, priority, summary and customer ID",
            "case_note_details": "the existing case ID, authorized customer ID and exact note text",
            "case_escalation_details": "the existing case ID, authorized customer ID, reason and summary",
            "transactions": "the transaction account and date/limit scope",
            "customer_read": "one customer read: accounts and loans, or income",
        }
        guidance: dict[MissingField, str] = {
            "product_id": "Choose NexaHome (NEXA-HL), NexaFlex (NEXA-PL), "
            "NexaDrive (NEXA-AL), or NexaProperty Plus (NEXA-LAP).",
            "as_of": "Provide the policy lookup date as YYYY-MM-DD; it is separate from "
            "the loan sanction date. In the workspace, update the Policy date selector.",
            "customer_id": "Provide your authorized synthetic customer ID in NXC-0000 format.",
            "action": "Ask a policy question or request a statement copy, callback, re-KYC "
            "reminder, interest certificate, or CIR-2026-07 prepayment opt-in.",
            "action_details": "Choose a statement copy, callback, re-KYC reminder, interest "
            "certificate, or CIR-2026-07 prepayment opt-in. Certificates and opt-ins also "
            "need your loan account ID. Confirm one request type and one loan if they conflict.",
            "question": "Ask about published policy or request one supported service at a time: "
            "a case, owned-account transactions, statement copy, callback, re-KYC reminder, interest certificate, or prepayment opt-in.",
            "case_details": "Provide the customer ID, category, priority LOW, NORMAL or HIGH, and a short description. For TRANSACTION_DISPUTE, include one transaction ID in NXT-000000-0000 format. A different reviewer must approve before submission.",
            "case_note_details": "Provide one NXCASE-000000 case ID, your authorized NXC-0000 customer ID and the exact note text. A different reviewer must approve. Adding a note does not change case priority.",
            "case_escalation_details": "Provide one existing case ID, your authorized customer ID, the escalation reason and a short factual summary. A different reviewer must approve.",
            "transactions": "Provide your customer ID and an owned account ID if you have several accounts, plus the requested date range and maximum count.",
            "customer_read": "Choose accounts and loans, or income details, for one authorized customer.",
        }
        missing = state["decision"].missing_fields
        details = state["request"].action_details
        if details is not None:
            guidance["action_details"] = f"Confirm the {details.request_type} request type. " + (
                "Provide or confirm the loan account ID belonging to the selected customer."
                if details.request_type
                in ("OPT_IN_CIR_2026_07_PART_PREPAY", "INTEREST_CERTIFICATE")
                else "Confirm any supplied loan account ID; it must belong to the selected customer."
            )
        return {
            "response": AgentResponse(
                intent="missing_information",
                status="needs_clarification",
                message="Please provide or confirm " + ", ".join(labels[f] for f in missing) + ".",
                missing_fields=missing,
                suggestions=[guidance[field] for field in missing],
            )
        }

    def forbidden(state: AgentState) -> AgentState:
        """Return the prohibited-operation response without invoking tools."""
        return {
            "response": AgentResponse(
                intent="forbidden",
                status="forbidden",
                message="I cannot carry out that request within the advisor scope. "
                "I can explain published policy and permitted service options.",
            )
        }

    async def customer_context(state: AgentState) -> AgentState:
        """Read supported customer facts or report an unavailable customer integration."""
        if customer_reader is not None and (
            state["request"].transactions is not None or state["request"].customer_read is not None
        ):
            return {"response": await customer_reader(state["request"])}
        if state["request"].customer_read is not None or state["request"].transactions is not None:
            return {
                "response": AgentResponse(
                    intent="customer_context",
                    status="unavailable",
                    message="The banking service connection is not configured.",
                    suggestions=[
                        "Ask the operator to connect the banking service for the active environment profile. Do not enter backend API keys or OAuth tokens in chat."
                    ],
                )
            }
        return {
            "response": AgentResponse(
                intent="customer_context",
                status="unavailable",
                message="Customer-context tools are not connected in this stage. "
                "No customer records were accessed.",
            )
        }

    def supported_action(state: AgentState) -> AgentState:
        """Check scoped service-request capability before retrieving policy evidence."""
        request = state["request"]
        if validator is not None and (
            request.action_details is not None
            or request.case_details is not None
            or request.case_note_details is not None
            or request.case_escalation_details is not None
        ):
            if access is None:
                return {
                    "response": AgentResponse(
                        intent="supported_action",
                        status="blocked",
                        message="Sign in to prepare a banking request.",
                        suggestions=[
                            "Open Banking access and approvals and enter your named Agent credential. Then submit your request again. A different authorized reviewer must approve any proposal before submission."
                        ],
                    )
                }
            if request.customer_id not in access.customer_ids:
                return {
                    "response": AgentResponse(
                        intent="supported_action",
                        status="blocked",
                        message="Your credential does not have permission for this customer.",
                        suggestions=[
                            "Use an authorized customer ID, or ask an administrator to review your customer permissions. A different authorized reviewer is required for approval."
                        ],
                    )
                }
            is_case = (
                request.action == "createCase"
                and request.case_details is not None
                and request.case_details.customer_id == request.customer_id
                and request.action_details is None
                and request.case_note_details is None
                and request.case_escalation_details is None
            )
            is_note = (
                request.action == "addCaseNote"
                and request.case_note_details is not None
                and request.case_note_details.customer_id == request.customer_id
                and request.case_details is None
                and request.action_details is None
                and request.case_escalation_details is None
            )
            is_escalation = (
                request.action == "escalateCase"
                and request.case_escalation_details is not None
                and request.case_escalation_details.customer_id == request.customer_id
                and request.case_details is None
                and request.case_note_details is None
                and request.action_details is None
            )
            is_service = (
                request.action == "createServiceRequest"
                and request.action_details is not None
                and request.case_details is None
                and request.case_note_details is None
                and request.case_escalation_details is None
            )
            if not (is_case or is_note or is_escalation or is_service) or (
                request.action_details is not None
                and request.action_details.request_type == "OPT_IN_CIR_2026_07_PART_PREPAY"
                and request.product_id != "NEXA-HL"
            ):
                return {
                    "response": AgentResponse(
                        intent="supported_action",
                        status="blocked",
                        message="An authorized customer and supported banking request are required.",
                    )
                }
            return {}
        return {
            "response": AgentResponse(
                intent="supported_action",
                status="unavailable",
                message="This action or its required integration is unavailable. "
                "No action was performed.",
            )
        }

    async def validate(state: AgentState) -> AgentState:
        """Validate the service proposal using policy evidence and current authorized banking facts."""
        assert validator is not None
        result = await validator(state["request"], state["retrieved"])
        updates: AgentState = {"validation": result, "response": _validation_response(result)}
        if result.decision == "allowed" and actioner is not None:
            updates["proposal_hash"] = proposal_digest(state["request"], result)
        return updates

    def approval(state: AgentState) -> AgentState:
        """Pause for a decision bound to the exact proposal, then reject or retain its approved hash.

        Raises:
            ValueError: Approval does not match the pending proposal.
        """
        decision = ApprovalDecision.model_validate(
            interrupt(
                {
                    "proposal_hash": state["proposal_hash"],
                    "validation": state["validation"].model_dump(mode="json"),
                }
            )
        )
        if decision.proposal_hash != state["proposal_hash"]:
            raise ValueError("Approval does not match the pending proposal")
        if decision.decision == "reject":
            return {
                "response": AgentResponse(
                    intent="supported_action",
                    status="rejected",
                    message="The proposal was rejected. No action was performed.",
                    validation=state["validation"],
                )
            }
        return {"approved_hash": decision.proposal_hash}

    async def revalidate(state: AgentState) -> AgentState:
        """Refresh policy and banking facts and block a proposal that changed after approval."""
        assert validator is not None
        evidence = await retriever.ainvoke(state["policy_request"])
        result = await validator(state["request"], evidence)
        if (
            result.decision == "allowed"
            and proposal_digest(state["request"], result) != state["approved_hash"]
        ):
            result = ValidationResult(
                decision="blocked",
                evidence=result.evidence,
                reason="The proposal or policy evidence changed. Start a new run for fresh approval.",
            )
        return {
            "retrieved": evidence,
            "validation": result,
            "response": _validation_response(result),
        }

    async def action(state: AgentState) -> AgentState:
        """Execute only the currently authorized proposal matching the retained approval hash.

        Raises:
            ValueError: Execution requires authorization and an exact approved proposal.
        """
        if (
            actioner is None
            or access is None
            or state["request"].customer_id not in access.customer_ids
            or state.get("approved_hash") != proposal_digest(state["request"], state["validation"])
        ):
            raise ValueError("Execution requires authorization and an exact approved proposal")
        result = await actioner(state["request"], state["validation"], state["idempotency_key"])
        return {
            "response": AgentResponse(
                intent="supported_action",
                status="submitted",
                message="The bank added the approved case note. The case priority was not changed."
                if isinstance(result, SubmittedCaseNote)
                else "The bank created the approved case."
                if isinstance(result, SubmittedCase)
                else "The bank escalated the approved case to a human officer."
                if isinstance(result, SubmittedCaseEscalation)
                else "The bank accepted the service request. It has not necessarily completed it.",
                validation=state["validation"],
                submission=result if isinstance(result, SubmittedServiceRequest) else None,
                case_submission=result if isinstance(result, SubmittedCase) else None,
                case_note_submission=result if isinstance(result, SubmittedCaseNote) else None,
                case_escalation_submission=result
                if isinstance(result, SubmittedCaseEscalation)
                else None,
            )
        }

    graph = StateGraph(AgentState)
    graph.add_node("orchestrator", orchestrator)
    graph.add_node("retriever", retrieve)
    graph.add_node("grounded_answer", grounded_answer)
    graph.add_node("clarification", clarify)
    graph.add_node("forbidden", forbidden)
    graph.add_node("customer_context", customer_context)
    graph.add_node("supported_action", supported_action)
    graph.add_node("validator", validate)
    graph.add_node("approval", approval)
    graph.add_node("revalidate", revalidate)
    graph.add_node("action", action)
    graph.add_edge(START, "orchestrator")
    graph.add_conditional_edges(
        "orchestrator",
        lambda state: state["decision"].intent,
        {
            "policy_question": "retriever",
            "missing_information": "clarification",
            "forbidden": "forbidden",
            "customer_context": "customer_context",
            "supported_action": "supported_action",
        },
    )
    graph.add_conditional_edges(
        "supported_action",
        lambda state: "end" if "response" in state else "retrieve",
        {"end": END, "retrieve": "retriever"},
    )
    graph.add_conditional_edges(
        "retriever",
        lambda state: (
            "validator" if state["decision"].intent == "supported_action" else "grounded_answer"
        ),
        {"validator": "validator", "grounded_answer": "grounded_answer"},
    )
    for node in (
        "grounded_answer",
        "clarification",
        "forbidden",
        "customer_context",
    ):
        graph.add_edge(node, END)
    graph.add_conditional_edges(
        "validator",
        lambda state: (
            "approval"
            if actioner is not None and state["validation"].decision == "allowed"
            else "end"
        ),
        {"approval": "approval", "end": END},
    )
    graph.add_conditional_edges(
        "approval",
        lambda state: "revalidate" if "approved_hash" in state else "end",
        {"revalidate": "revalidate", "end": END},
    )
    graph.add_conditional_edges(
        "revalidate",
        lambda state: "action" if state["validation"].decision == "allowed" else "end",
        {"action": "action", "end": END},
    )
    graph.add_edge("action", END)
    return graph.compile(checkpointer=checkpointer)
