"""Read explicitly selected bank facts within the caller's current customer scope."""

from __future__ import annotations

import httpx
from ddtrace import tracer

from app.models.agent import AgentRequest, AgentResponse
from app.models.banking_mcp import CustomerIncome
from app.models.validation import ValidationAccess
from app.services.transactions import read_transactions
from app.services.validation import read_accounts


@tracer.wrap(name="banking.customer_context", resource="customer_read")
async def read_customer_context(
    request: AgentRequest, client: httpx.AsyncClient, access: ValidationAccess | None
) -> AgentResponse:
    if access is None:
        return AgentResponse(
            intent="customer_context",
            status="blocked",
            message="Sign in to access banking records.",
            suggestions=[
                "Open Banking access and approvals and enter your named Agent credential. Then submit your request again."
            ],
        )
    if request.customer_id not in access.customer_ids:
        return AgentResponse(
            intent="customer_context",
            status="blocked",
            message="Your credential does not have permission for this customer.",
            suggestions=[
                "Use a customer your credential is authorized to access, or ask an administrator to review your customer permissions. Signing in again does not grant additional access."
            ],
        )
    if request.transactions is not None:
        return await read_transactions(request, client, access)
    assert request.customer_id is not None
    if request.customer_read == "accounts":
        accounts = await read_accounts(request.customer_id, client)
        return AgentResponse(
            intent="customer_context",
            status="answered",
            message="The bank returned the customer's accounts and loans.",
            accounts=accounts,
        )
    if request.customer_read == "income":
        response = await client.get(f"v1/customers/{request.customer_id}/income")
        response.raise_for_status()
        income = CustomerIncome.model_validate_json(response.content, strict=True)
        if income.customer_id != request.customer_id:
            raise ValueError("Banking response customer differs from authorized customer")
        return AgentResponse(
            intent="customer_context",
            status="answered",
            message="The bank returned the customer's disclosed income and verification status.",
            income=income,
        )
    raise ValueError("A supported customer read is required")
