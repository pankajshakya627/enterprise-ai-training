from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import httpx
import pytest
from pydantic import ValidationError

from app.models.agent import AgentRequest
from app.models.banking_mcp import TransactionDetails, TransactionRead
from app.models.validation import ValidationAccess
from app.services.transactions import read_transactions

RECORD = {
    "txn_id": "NXT-1",
    "account_id": "NXA-100001",
    "txn_date": "2026-11-10",
    "amount": 100,
    "direction": "debit",
    "channel": "UPI",
    "narration": "Synthetic purchase",
    "category": "shopping",
    "balance_after": 900,
}


@pytest.mark.parametrize(
    "mode",
    [
        "selected",
        "usd",
        "only_owned",
        "no_dates",
        "cursor",
        "empty",
        "no_access",
        "foreign_customer",
        "foreign_account",
        "several",
        "no_accounts",
        "bad_id",
        "duplicate_accounts",
        "bad_customer",
        "too_many",
        "duplicate_rows",
        "wrong_account",
        "before",
        "after",
        "bad_shape",
        "http",
    ],
)
def test_transactions_enforce_scope_and_return_one_bounded_page(mode: str) -> None:
    calls: list[httpx.Request] = []
    details = {
        "account_id": "NXA-100001",
        "from_date": "2026-11-01",
        "to_date": "2026-11-14",
        "limit": 5,
    }
    if mode in ("only_owned", "several", "no_accounts"):
        details["account_id"] = None
    if mode == "foreign_account":
        details["account_id"] = "NXA-FOREIGN"
    if mode == "no_dates":
        details.pop("from_date")
        details.pop("to_date")
    if mode == "cursor":
        details["cursor"] = "5"
    request = AgentRequest(
        query="Get at most five transactions from an owned account for 1–14 November 2026",
        customer_id="NXC-0001",
        transactions=details,
    )
    access = (
        None
        if mode == "no_access"
        else ValidationAccess(customer_ids=set() if mode == "foreign_customer" else {"NXC-0001"})
    )

    def handle(value: httpx.Request) -> httpx.Response:
        calls.append(value)
        assert value.method == "GET"
        if value.url.path.endswith("/accounts"):
            owned: list[dict[str, object]] = [{"account_id": "NXA-100001"}]
            if mode == "several":
                owned.append({"account_id": "NXA-100002"})
            if mode == "no_accounts":
                owned = []
            if mode == "bad_id":
                owned = [{"account_id": None}]
            if mode == "duplicate_accounts":
                owned *= 2
            return httpx.Response(
                200,
                json={
                    "customer_id": "NXC-0002" if mode == "bad_customer" else "NXC-0001",
                    "accounts": owned,
                    "loans": [],
                },
            )
        assert value.url.path == "/v1/accounts/NXA-100001/transactions"
        assert value.url.params["customer_id"] == "NXC-0001"
        assert value.url.params["limit"] == "5"
        if mode != "no_dates":
            assert value.url.params["from"] == "2026-11-01"
            assert value.url.params["to"] == "2026-11-14"
        else:
            assert "from" not in value.url.params and "to" not in value.url.params
        if mode == "cursor":
            assert value.url.params["cursor"] == "5"
        row = deepcopy(RECORD)
        if mode == "usd":
            row["currency"] = "USD"
        if mode == "wrong_account":
            row["account_id"] = "NXA-100002"
        if mode in ("before", "after"):
            row["txn_date"] = "2026-10-31" if mode == "before" else "2026-11-15"
        items = [] if mode == "empty" else [row]
        if mode in ("too_many", "duplicate_rows"):
            items *= 6 if mode == "too_many" else 2
        return httpx.Response(
            503 if mode == "http" else 200,
            json={} if mode == "bad_shape" else {"items": items, "next_cursor": "5"},
        )

    async def run():
        async with httpx.AsyncClient(
            base_url="http://bank/", transport=httpx.MockTransport(handle)
        ) as client:
            return await read_transactions(request, client, access)

    if mode in (
        "bad_id",
        "duplicate_accounts",
        "bad_customer",
        "too_many",
        "duplicate_rows",
        "wrong_account",
        "before",
        "after",
        "bad_shape",
        "http",
    ):
        with pytest.raises((ValueError, httpx.HTTPError)):
            asyncio.run(run())
    else:
        result = asyncio.run(run())
        if mode in ("no_access", "foreign_customer", "foreign_account"):
            assert result.status == "blocked"
        elif mode in ("several", "no_accounts"):
            assert result.status == "needs_clarification"
            assert result.missing_fields == ["transactions"] and result.suggestions
        else:
            assert result.status == "answered" and result.transactions is not None
            assert result.transactions.account_id == "NXA-100001"
            assert len(result.transactions.items) == (0 if mode == "empty" else 1)
            assert result.transactions.next_cursor == "5"
            assert json.loads(result.model_dump_json())["transactions"]["items"] == (
                []
                if mode == "empty"
                else [{**RECORD, "currency": "USD"}]
                if mode == "usd"
                else [RECORD]
            )
    assert len(calls) == (
        0
        if mode in ("no_access", "foreign_customer")
        else 1
        if mode
        in (
            "foreign_account",
            "several",
            "no_accounts",
            "bad_id",
            "duplicate_accounts",
            "bad_customer",
        )
        else 2
    )


def test_transaction_contract_requires_ordered_dates_and_an_account_for_the_tool() -> None:
    with pytest.raises(ValidationError):
        TransactionDetails(from_date="2026-11-14", to_date="2026-11-01")
    with pytest.raises(ValidationError):
        TransactionRead.model_validate({"customer_id": "NXC-0001"})


def test_transaction_limit_is_enforced_with_unique_rows() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/accounts"):
            return httpx.Response(
                200,
                json={
                    "customer_id": "NXC-0001",
                    "accounts": [{"account_id": "NXA-100001"}],
                    "loans": [],
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [{**RECORD, "txn_id": f"NXT-{index}"} for index in range(6)],
                "next_cursor": None,
            },
        )

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="http://bank/", transport=httpx.MockTransport(handle)
        ) as client:
            await read_transactions(
                AgentRequest(
                    query="Get five transactions",
                    customer_id="NXC-0001",
                    transactions={"account_id": "NXA-100001", "limit": 5},
                ),
                client,
                ValidationAccess(customer_ids={"NXC-0001"}),
            )

    with pytest.raises(ValueError, match="differ from the authorized query"):
        asyncio.run(run())


@pytest.mark.parametrize("kind", ["accounts", "income"])
@pytest.mark.parametrize(
    "mode", ["allowed", "no_access", "foreign", "wrong_customer", "bad_shape", "http"]
)
def test_customer_fact_reads_enforce_scope_and_validate_bank_response(kind: str, mode: str) -> None:
    from app.services.customer_context import read_customer_context

    calls = []
    body = (
        {"customer_id": "NXC-0010", "accounts": [{"account_id": "NXA-100010"}], "loans": []}
        if kind == "accounts"
        else {
            "customer_id": "NXC-0010",
            "disclosed_income": {"type": "net_monthly_salary", "amount": 100000},
            "income_verification": {"status": "VERIFIED", "method": "SALARY_CREDITS"},
        }
    )
    if mode == "wrong_customer":
        body["customer_id"] = "NXC-0001"

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "GET" and request.url.path == f"/v1/customers/NXC-0010/{kind}"
        return httpx.Response(
            503 if mode == "http" else 200, json={} if mode == "bad_shape" else body
        )

    async def run():
        async with httpx.AsyncClient(
            base_url="http://bank/", transport=httpx.MockTransport(respond)
        ) as client:
            return await read_customer_context(
                AgentRequest(query=f"Show my {kind}", customer_id="NXC-0010", customer_read=kind),
                client,
                None
                if mode == "no_access"
                else ValidationAccess(customer_ids=set() if mode == "foreign" else {"NXC-0010"}),
            )

    if mode in ("wrong_customer", "bad_shape", "http"):
        with pytest.raises((ValueError, httpx.HTTPError)):
            asyncio.run(run())
    else:
        result = asyncio.run(run())
        assert result.status == ("blocked" if mode in ("no_access", "foreign") else "answered")
        if result.status == "answered":
            assert getattr(result, kind).model_dump(mode="json") == body
    assert len(calls) == (0 if mode in ("no_access", "foreign") else 1)


def test_customer_reader_rejects_an_unspecified_read_without_bank_work() -> None:
    from app.services.customer_context import read_customer_context

    async def run() -> None:
        async with httpx.AsyncClient(base_url="http://bank/") as client:
            await read_customer_context(
                AgentRequest(query="Help", customer_id="NXC-0010"),
                client,
                ValidationAccess(customer_ids={"NXC-0010"}),
            )

    with pytest.raises(ValueError, match="supported customer read"):
        asyncio.run(run())


@pytest.mark.parametrize("authenticated", [False, True])
def test_customer_read_authentication_and_permission_guidance_are_distinct(
    authenticated: bool,
) -> None:
    from app.services.customer_context import read_customer_context

    async def run():
        async with httpx.AsyncClient() as client:
            return await read_customer_context(
                AgentRequest(query="Show income", customer_id="NXC-0010", customer_read="income"),
                client,
                ValidationAccess(customer_ids=set()) if authenticated else None,
            )

    response = asyncio.run(run())
    assert response.status == "blocked" and response.suggestions
    assert ("permission" if authenticated else "Sign in") in response.message
