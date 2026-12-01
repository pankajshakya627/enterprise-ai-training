"""Prepare, load, review and recover saved service-request runs in Streamlit."""

from __future__ import annotations

import re
from datetime import date
from typing import get_args
from uuid import UUID

import httpx
import streamlit as st
from pydantic import ValidationError

from app.models.agent import AgentRequest, AgentResponse
from app.models.agent_run import AgentRunResponse
from app.models.validation import ServiceRequestDetails, ServiceRequestType, ValidationAccess

_FIELD_REPLY = re.compile(
    r"(?:(?:for\s+|(?:the\s+)?customer\s+id\s+is\s+)?NXC-[0-9]{4}|"
    r"NXA-[0-9]{6}|NXL-[A-Z0-9]+-[0-9]{4}|NXCASE-[0-9]{6}|"
    r"NEXA-(?:HL|PL|AL|LAP)|[0-9]{4}-[0-9]{2}-[0-9]{2})[.!]?",
    re.IGNORECASE,
)


def _chat_request(
    prompt: str, as_of: date, product_id: str | None, *, default_date: bool
) -> AgentRequest:
    """Continue explicit or field-only replies and send complete new requests alone."""
    prompt = prompt.strip()
    pending = st.session_state.get("agent_pending_query")
    label, _, detail = prompt.partition(":")
    reply = detail.strip() if label.casefold() == "clarification" else ""
    if pending and (reply or _FIELD_REPLY.fullmatch(prompt)):
        prompt = f"{pending}\nClarification: {reply or prompt}"
    else:
        st.session_state.pop("agent_pending_query", None)
    return AgentRequest(
        query=prompt,
        as_of=None if default_date else as_of,
        default_as_of=as_of if default_date else None,
        product_id=product_id,
    )


def clear_run() -> None:
    """Discard the loaded proposal and prior error when the active credential or run changes."""
    st.session_state.pop("agent_run", None)
    st.session_state.pop("agent_run_error", None)


def clear_conversation() -> None:
    """Clear customer text and loaded results when the operator or conversation changes."""
    clear_run()
    st.session_state.pop("agent_pending_query", None)
    st.session_state.pop("agent_chat_turns", None)
    st.session_state.pop("agent_access_required", None)
    st.session_state.pop("agent_private_context", None)
    st.session_state.pop("agent_reviewer_token", None)


def credential_changed() -> None:
    """Preserve guest messages on sign-in; discard protected context on identity changes."""
    st.session_state.pop("agent_identity", None)
    st.session_state.pop("agent_login_error", None)
    private = (
        st.session_state.get("agent_private_context", False)
        or st.session_state.get("agent_run") is not None
        or any(
            isinstance(turn.get("result"), AgentRunResponse)
            for turn in st.session_state.get("agent_chat_turns", [])
        )
    )
    if private or not st.session_state.get("agent_token"):
        clear_conversation()
    else:
        clear_run()
        st.session_state.pop("agent_pending_query", None)


def http_error_message(response: httpx.Response) -> str:
    """Map only known error codes to safe sign-in, permission or operator guidance."""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if response.status_code == 503 and detail == "Staff sign-in is unavailable":
        return "Staff sign-in is unavailable. Ask the operator to check the Agent API's staff MongoDB connection."
    if response.status_code == 503 and detail == "Agent run storage unavailable":
        return "Agent run storage is unavailable. Check the Agent API's MongoDB/Atlas connection, then load any saved run before retrying."
    if response.status_code == 503 and detail == "Banking authorization required":
        return "The banking service needs authorization. Ask the operator to run the Horizon login helper for the active environment profile, then reload any saved run. Do not paste backend API keys or OAuth tokens into chat."
    if response.status_code == 403 and detail == "Named agent credentials are required":
        return "Sign in to continue. Open Banking access and approvals, enter a configured named Agent credential, and submit your request again."
    if (
        response.status_code == 422
        and isinstance(detail, list)
        and any(
            issue.get("type") == "extra_forbidden" and issue.get("loc") == ["body", "default_as_of"]
            for issue in detail
            if isinstance(issue, dict)
        )
    ):
        return "The Agent API is older than this workspace. Restart it with the matching application version, then retry your request. (HTTP 422)"
    message = {
        401: "Credential rejected. Open Banking access and approvals and enter a configured named Agent credential, then submit your request again.",
        403: "Access denied. Check your named agent credential and its customer access. Approval requires a different authorized reviewer; ask an administrator for missing permissions.",
        404: "Saved run not found or not accessible with this credential. Check the run ID and use its owner or an authorized reviewer credential.",
        409: "This run cannot perform that operation in its current state. Load the saved run and check its status and approval expiry before continuing.",
        422: "The request was rejected. Check the customer ID, request details and notes; remove sensitive identifiers or instruction overrides.",
        503: "The Agent API could not complete the operation. Check the RAG and banking services and Agent API logs. Load any saved run before retrying.",
    }.get(
        response.status_code,
        "The Agent API could not complete the operation. Load any saved run before retrying.",
    )
    return f"{message} (HTTP {response.status_code})"


def request_run(
    client: httpx.Client, method: str, path: str, token: str, body: dict | None = None
) -> AgentRunResponse | None:
    """Call a durable-run endpoint and retain either a validated result or a safe UI error.

    Args:
        body: JSON payload for the selected Agent API operation.

    Returns:
        Validated run view, or None after retaining a safe request error.
    """
    clear_run()
    if token:
        st.session_state["agent_private_context"] = True
    if st.session_state.get("workspace") == "Agent chat":
        path = "/v2" + path
    try:
        response = client.request(
            method, path, headers={"Authorization": "Bearer " + token}, json=body
        )
        response.raise_for_status()
        result = AgentRunResponse.model_validate(response.json())
    except httpx.HTTPStatusError as exc:
        st.session_state["agent_access_required"] = exc.response.status_code in (401, 403)
        st.session_state["agent_run_error"] = http_error_message(exc.response)
        return None
    except httpx.HTTPError:
        st.session_state["agent_access_required"] = False
        st.session_state["agent_run_error"] = (
            "The Agent API connection failed or timed out. Check that the service is running. "
            "Load any saved run before retrying; for an uncertain submission, retry that same run."
        )
        return None
    except ValueError:
        st.session_state["agent_access_required"] = False
        st.session_state["agent_run_error"] = (
            "The Agent API returned an invalid response. Load any saved run before retrying."
        )
        return None
    st.session_state["agent_run"] = result
    return result


def sign_out() -> None:
    """End local staff access and remove private conversation state."""
    st.session_state["agent_token"] = ""
    st.session_state.pop("agent_run_id", None)
    credential_changed()


def staff_login(client: httpx.Client) -> str:
    """Render named staff login and explain operator-managed service credentials."""
    st.subheader("Staff sign-in", anchor=False)
    token = st.text_input(
        "Agent credential",
        type="password",
        key="agent_token",
        on_change=credential_changed,
        persist_state="session",
        placeholder="Your named staff API credential",
        help="Ask your administrator for your named staff credential. Your customer ID is not a login.",
    )
    st.markdown(
        "Use the **token** from **your own entry in AGENT_PRINCIPALS** in the active private environment file "
        "(for deployed banking, `.env.deployed`). Do not enter the whole JSON, a customer ID, "
        "a bank API key or a Horizon OAuth token."
    )
    if st.button("Sign in", disabled=not token):
        st.session_state.pop("agent_identity", None)
        st.session_state.pop("agent_login_error", None)
        try:
            response = client.get(
                "/v2/agent/session", headers={"Authorization": "Bearer " + token}, timeout=10
            )
            response.raise_for_status()
            st.session_state["agent_identity"] = ValidationAccess.model_validate(response.json())
        except httpx.HTTPStatusError as exc:
            st.session_state["agent_login_error"] = (
                "Credential rejected. Use your named staff credential supplied by your administrator."
                if exc.response.status_code in (401, 403)
                else "Staff sign-in is unavailable. Ask the operator to check the Agent API and staff database."
            )
        except httpx.HTTPError, ValueError:
            st.session_state["agent_login_error"] = (
                "Staff sign-in could not be verified. Check the Agent service connection and try again."
            )
    if identity := st.session_state.get("agent_identity"):
        st.success(f"Signed in as {identity.principal_id}")
        st.caption("Authorized customers: " + (", ".join(sorted(identity.customer_ids)) or "None"))
        st.caption(
            "Reviewer permission: "
            + (
                "Yes; only another person's proposals"
                if identity.can_approve
                else "No; ask a different authorized reviewer"
            )
        )
    elif token:
        st.caption("Credential entered. Select Sign in to verify your staff identity.")
    if error := st.session_state.get("agent_login_error"):
        st.error(error)
    if token:
        st.button("Sign out", on_click=sign_out)
    with st.expander("Service login guide"):
        st.markdown(
            "**Policy questions:** no banking login is required.\n\n"
            "**Banking reads and proposals:** use your named Agent credential above. Put an authorized customer ID, such as NXC-0010, in your query.\n\n"
            "**Approval:** keep your Agent credential unchanged. A different authorized reviewer enters their own credential in the Reviewer credential field below a proposal.\n\n"
            "**Banking API and MCP:** the Agent manages their connection. Backend keys stay in the operator's private environment file. A staff login does not establish or prove that backend connection.\n\n"
            "**Feedback review:** uses the separate feedback-review credential in Review feedback."
        )
        st.caption(
            "For deployed Horizon MCP only, the operator can refresh browser consent from the application terminal:"
        )
        st.code(
            "uv run --locked --no-sync --env-file .env.deployed python -m app.mcp.horizon_login",
            language="bash",
        )
        st.caption(
            "Local stdio MCP does not require Horizon login. Staff SSO is not configured. Sign out clears this browser's private context; it does not rotate a staff credential."
        )
    return token


def agent_workspace(
    client: httpx.Client, as_of: date, product_id: str | None, *, default_date: bool = False
) -> None:
    """Render the owner-to-reviewer service-request workflow and safe saved-run recovery.

    Args:
        product_id: Product id identifying the scoped record.

    Example:
        agent_workspace(client, policy_date, selected_product)
    """
    st.title("Policy and service agent", anchor=False)
    st.caption("A different authorized reviewer must approve each proposal before submission.")
    with st.container(border=True):
        token = staff_login(client)
    if not token:
        clear_conversation()
        st.info("Enter your owner or reviewer credential. Customer access is checked by the API.")
        return

    st.caption(
        "Ask a policy question or describe a service request. Reply with missing details "
        "when the agent asks for clarification. Use ‘Clarification:’ before a longer reply."
    )
    st.button("New agent conversation", on_click=clear_conversation)
    prompt = st.chat_input("Ask about policy or request a service…", max_chars=2000)
    if prompt:
        try:
            request = _chat_request(prompt, as_of, product_id, default_date=default_date)
        except ValidationError:
            st.error(
                "Keep the request and its clarifications within 2,000 characters. "
                "Start a new conversation to restate the complete request."
            )
        else:
            result = request_run(
                client, "POST", "/agent/runs", token, request.model_dump(mode="json")
            )
            if result is not None:
                st.session_state["agent_run_id"] = str(result.run_id)
                if result.response is not None and result.response.status == "needs_clarification":
                    st.session_state["agent_pending_query"] = request.query
                else:
                    st.session_state.pop("agent_pending_query", None)

    with st.expander("Start a request"):
        with st.form("agent_start"):
            customer = st.text_input("Customer ID", key="agent_customer")
            kind = st.selectbox(
                "Request type", get_args(ServiceRequestType.__value__), key="agent_kind"
            )
            loan = st.text_input("Loan account ID (required for opt-in and certificate)")
            notes = st.text_area("Request notes (optional)", max_chars=500)
            st.caption(f"Policy scope: {as_of.isoformat()} · {product_id or 'all products'}")
            start = st.form_submit_button("Prepare for approval")
        if start:
            try:
                request = AgentRequest(
                    query=f"Prepare a {kind} service request for this customer.",
                    customer_id=customer,
                    as_of=as_of,
                    product_id=product_id,
                    action="createServiceRequest",
                    action_details=ServiceRequestDetails(
                        request_type=kind,
                        loan_account_id=loan.strip() or None,
                        notes=notes.strip() or None,
                    ),
                )
            except ValidationError:
                st.error("Check the customer ID and request details.")
            else:
                clear_conversation()
                result = request_run(
                    client, "POST", "/agent/runs", token, request.model_dump(mode="json")
                )
                if result is not None:
                    st.session_state["agent_run_id"] = str(result.run_id)

    run_id = st.text_input("Saved run ID", key="agent_run_id", on_change=clear_run)
    if st.button("Load saved run"):
        try:
            identifier = UUID(run_id)
        except ValueError:
            clear_run()
            st.error("Enter a valid saved run ID.")
        else:
            clear_conversation()
            request_run(client, "GET", f"/agent/runs/{identifier}", token)

    if error := st.session_state.get("agent_run_error"):
        st.error(error)
    result = st.session_state.get("agent_run")
    if result is None:
        return
    st.write(f"Status: {result.status}")
    st.code(str(result.run_id), language=None)
    st.caption(f"Approval expires: {result.expires_at.isoformat()}")
    if result.response is not None:
        st.write(result.response.message)
        for suggestion in result.response.suggestions:
            st.info(suggestion)
        if result.response.answer is not None:
            for citation in result.response.answer.citations:
                with st.expander(f"[{citation.evidence_id}] {citation.matched_child.title}"):
                    st.text(citation.quote)
                    st.caption(
                        f"{citation.matched_child.doc_id} · "
                        f"v{citation.matched_child.policy_version}"
                    )
        if result.response.validation is not None:
            with st.expander("Proposal and policy evidence", expanded=True):
                st.json(result.response.validation.model_dump(mode="json"))
        if result.response.submission is not None:
            st.success("The bank received this request. Receipt acceptance is not completion.")
            st.json(result.response.submission.model_dump(mode="json"))

    review_run(client, result, token)


def review_run(client: httpx.Client, result: AgentRunResponse, token: str) -> None:
    """Keep exact reviewer approval and uncertain-write recovery shared by both views."""
    if result.status == "pending_approval" and result.proposal_hash is not None:
        st.caption(f"Proposal fingerprint: {result.proposal_hash}")
        with st.form("agent_approval"):
            reviewer_token = st.text_input(
                "Reviewer credential",
                type="password",
                key="agent_reviewer_token",
                help="Use a different authorized reviewer. Leave blank if already signed in as reviewer. Your Agent credential and conversation stay unchanged.",
            )
            decision = st.radio("Reviewer decision", ["reject", "approve"], horizontal=True)
            confirmed = st.checkbox("I reviewed this exact proposal and its policy evidence.")
            submit = st.form_submit_button("Submit reviewer decision")
        if submit:
            if not confirmed:
                st.warning("Review the proposal and confirm before submitting a decision.")
            else:
                st.session_state.pop("agent_reviewer_token", None)
                request_run(
                    client,
                    "POST",
                    f"/agent/runs/{result.run_id}/approval",
                    reviewer_token or token,
                    {"decision": decision, "proposal_hash": result.proposal_hash},
                )
                if reviewer_token:
                    decision_error = st.session_state.get("agent_run_error")
                    request_run(client, "GET", f"/agent/runs/{result.run_id}", token)
                    if decision_error:
                        st.session_state["agent_run_error"] = decision_error
                st.rerun()
    elif result.status == "unconfirmed":
        st.warning("The bank may already have received this operation. Keep this saved run.")
        if st.button("Retry the same approved operation"):
            request_run(client, "POST", f"/agent/runs/{result.run_id}/retry", token)
            st.rerun()


def chat_response(response: AgentResponse) -> None:
    """Render policy evidence, banking data and approval-required proposals in a chat turn."""
    st.write(response.message)
    for suggestion in response.suggestions:
        st.info(suggestion)
    if response.answer is not None:
        for citation in response.answer.citations:
            with st.expander(f"[{citation.evidence_id}] {citation.matched_child.title}"):
                st.text(citation.quote)
                st.caption(
                    f"{citation.matched_child.doc_id} · v{citation.matched_child.policy_version}"
                )
    if response.transactions is not None:
        st.dataframe(
            [row.model_dump(mode="json") for row in response.transactions.items], hide_index=True
        )
        if response.transactions.next_cursor is not None:
            st.caption("More transactions exist. This response stops at your requested limit.")
    if response.accounts is not None:
        st.markdown("**Accounts**")
        st.dataframe(response.accounts.accounts, hide_index=True)
        st.markdown("**Loans**")
        st.dataframe(response.accounts.loans, hide_index=True)
    if response.income is not None:
        st.markdown("**Disclosed income and verification status**")
        st.json(response.income.model_dump(mode="json"))
    if response.validation is not None:
        proposal = (
            response.validation.case_note_proposal
            or response.validation.case_escalation_proposal
            or response.validation.case_proposal
            or response.validation.proposal
        )
        if proposal is not None:
            with st.expander(
                "Approved action" if response.status == "submitted" else "Review proposed action",
                expanded=True,
            ):
                st.json(proposal.model_dump(mode="json"))
                if response.status != "submitted":
                    st.caption(
                        "A different authorized reviewer must approve this exact proposal before submission."
                    )
            with st.expander("Policy evidence for this action"):
                for item in response.validation.evidence:
                    source = item.citation
                    st.caption(
                        f"{source.doc_id} · v{source.policy_version} · clause {source.clause or 'complete instrument'} · effective {source.effective_date}"
                    )
                    st.text(item.quote)
    if response.case_note_submission is not None:
        st.success(
            f"Note {response.case_note_submission.note.note_id} was added to case {response.case_note_submission.note.case_id}."
        )
    if response.case_escalation_submission is not None:
        receipt = response.case_escalation_submission.escalation
        st.success(
            f"Case {receipt.case_id} was escalated as {receipt.escalation_id}. "
            f"The bank reported a service target of {receipt.sla_hours} hours."
        )
    if response.case_submission is not None:
        st.success(f"Case {response.case_submission.case.case_id} was created.")
    if response.submission is not None:
        st.success(
            f"Service request {response.submission.service_request.service_request_id} was received; completion is pending."
        )


def chat_workspace(
    client: httpx.Client, as_of: date, product_id: str | None, *, default_date: bool = False
) -> None:
    """Use one prompt for policy, owned transactions, cases and service requests."""
    st.title("NexaAssist", anchor=False)
    st.caption(
        "Ask about loan policies, view transactions, dispute a charge, or prepare a case, escalation, or service request."
    )
    show_access = st.session_state.get("agent_access_required", False)
    access_container = st.container() if show_access else st.sidebar
    with access_container.expander("Banking access and approvals", expanded=show_access):
        token = staff_login(client)
        st.caption(
            "Policy questions work without a credential. Banking reads and proposals require authorized customer access."
        )
        run_id = st.text_input("Saved run ID", key="agent_run_id")
        load = st.button("Load saved run")
    turns = st.session_state.setdefault("agent_chat_turns", [])
    if load:
        try:
            identifier = UUID(run_id)
        except ValueError:
            st.error("Enter a valid saved run ID.")
        else:
            result = request_run(client, "GET", f"/agent/runs/{identifier}", token)
            if result is not None:
                turns.append({"prompt": None, "result": result})

    if not turns:
        st.markdown(
            "Try **Maximum loan amount for NexaHome**, **Eligibility for auto loan**, "
            "**Get at most five transactions from 1–14 November 2026**, or "
            "**Prepare a LOW-priority LOAN_ENQUIRY case about home-loan documents for your authorized customer**."
        )
    current = st.session_state.get("agent_run")
    for turn in turns:
        if turn["prompt"] is not None:
            with st.chat_message("user"):
                st.write(turn["prompt"])
        value = turn.get("result")
        if (
            isinstance(value, AgentRunResponse)
            and current is not None
            and value.run_id == current.run_id
        ):
            value = turn["result"] = current
        with st.chat_message("assistant"):
            response = value.response if isinstance(value, AgentRunResponse) else value
            if response is not None:
                chat_response(response)
            if turn.get("error"):
                st.error(turn["error"])
            if isinstance(value, AgentRunResponse) and value.status in (
                "pending_approval",
                "unconfirmed",
            ):
                st.caption(f"Status: {value.status} · Saved run: {value.run_id}")

    if error := st.session_state.get("agent_run_error"):
        st.error(error)
    if current is not None:
        review_run(client, current, token)
    if st.session_state.get("agent_pending_query"):
        st.caption(
            "Start a new request in the same box. To answer the clarification, enter the "
            "requested ID or date by itself, or start a longer reply with ‘Clarification:’."
        )
    prompt = st.chat_input(
        "Ask NexaAssist anything about your banking or policies…",
        max_chars=2000,
        key="agent_chat_input",
    )
    if prompt:
        try:
            request = _chat_request(prompt, as_of, product_id, default_date=default_date)
        except ValidationError:
            st.error(
                "Keep the request and clarifications within 2,000 characters. Start a new chat to restate it."
            )
            return
        result_value: AgentRunResponse | AgentResponse | None = None
        with st.spinner("Checking your request…"):
            if token:
                result_value = request_run(
                    client, "POST", "/agent/runs", token, request.model_dump(mode="json")
                )
            else:
                clear_run()
                try:
                    reply = client.post("/v2/agent", json=request.model_dump(mode="json"))
                    reply.raise_for_status()
                    result_value = AgentResponse.model_validate(reply.json())
                except httpx.HTTPStatusError as exc:
                    st.session_state["agent_access_required"] = exc.response.status_code in (
                        401,
                        403,
                    )
                    st.session_state["agent_run_error"] = http_error_message(exc.response)
                except httpx.HTTPError, ValueError:
                    st.session_state["agent_access_required"] = False
                    st.session_state["agent_run_error"] = (
                        "The agent could not complete this request. Check the Agent API and try again."
                    )
        turns.append(
            {
                "prompt": prompt,
                "result": result_value,
                "error": st.session_state.pop("agent_run_error", None),
            }
        )
        response = (
            result_value.response if isinstance(result_value, AgentRunResponse) else result_value
        )
        if response is not None:
            st.session_state["agent_access_required"] = (
                response.status == "blocked"
                and response.intent in ("customer_context", "supported_action")
            )
        if response is not None and response.status == "needs_clarification":
            st.session_state["agent_pending_query"] = request.query
        elif response is not None:
            st.session_state.pop("agent_pending_query", None)
        st.rerun()
