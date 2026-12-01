# Use the deployed Banking MCP over Streamable HTTP

Connect MCP clients to `https://nexa-banking-mcp.fastmcp.app/mcp`. Horizon hosts the MCP gateway. The Render service receives banking requests from Horizon and stores synthetic cases and service-request receipts. Use the Horizon endpoint for tool calls and the Render `/ready` endpoint to check storage readiness. [Horizon deployments](https://horizon.prefect.io/mcp-pankaj/servers/nexa-banking-mcp/deployments) · [Render readiness](https://nexa-banking-api.onrender.com/ready)

## Connect MCP Inspector

1. Open the standalone `nexa-banking-mcp` checkout. Install Python 3.14, uv and a Node.js version supported by MCP Inspector. Run `uv sync --locked` from that checkout. [MCP Inspector requirements](https://modelcontextprotocol.io/docs/tools/inspector)
2. Configure the trusted operator's private `.env` with the settings below. Obtain the existing backend token and signing key through the deployment owner. Keep them in the trusted local configuration.

   ```dotenv
   BANKING_MCP_TRANSPORT=http
   BANKING_MCP_AUTH_MODE=oauth
   BANKING_MCP_URL=https://nexa-banking-mcp.fastmcp.app/mcp
   BANKING_BASE_URL=https://nexa-banking-api.onrender.com/
   BANKING_MCP_CUSTOMER_IDS='["NXC-0010"]'
   BANKING_API_TOKEN=<existing Render backend credential>
   BANKING_MCP_SIGNING_KEY=<existing Horizon signing key>
   BANKING_MCP_OAUTH_STORAGE_KEY=<local Fernet cache key>
   ```

3. Launch the read-only Inspector from the standalone checkout that contains `app/mcp/horizon_inspector.py`.

   ```sh
   uv run --locked --no-sync python -m app.mcp.horizon_inspector
   ```

4. Open the local Inspector URL printed by the launcher in your existing Chrome profile. Connect to the configured Horizon server, confirm **HTTP Streamable HTTP**, and complete Horizon OAuth if prompted. In Inspector 2.13.0, open **Tools** and confirm **Tools (12)**.
5. Select a read tool. In **Edit as JSON**, paste the complete arguments object shown below. In form mode, fill the fields shown under `request`. Select **Execute Tool** and inspect **Results → Structured Output**. The launcher provides a signed customer scope valid for 330 seconds. Restart it and reconnect when that scope expires.

When Gateway Authentication is enabled, Horizon requires OAuth for the connection. Banking reads require signed application scope regardless of the gateway setting. The read-only launcher supplies that scope. Approved writes additionally require a grant for the exact tool, payload and idempotency key.

### Test additional synthetic customers

The standalone banking fixture on `feature/approved-banking-swagger` has 48 customer IDs, from `NXC-0001` through `NXC-0048`. The original NexaAssist fixture has 27. Customer IDs are record identifiers. Streamlit credentials belong to named staff. An authorized staff identity can cover several customers.

To print the explicit allowlist for the full synthetic fixture, run this in the standalone `nexa-banking-mcp` checkout:

```sh
python3 - <<'PY'
import json
from pathlib import Path
from shlex import quote

rows = json.loads(Path("app/data/customers/customers.json").read_text())
ids = sorted({row["customer_id"] for row in rows})
print("BANKING_MCP_CUSTOMER_IDS=" + quote(json.dumps(ids)))
PY
```

If your operator account is authorized for the full training fixture, copy the printed line into the standalone checkout's private `.env` and restart Inspector to issue a fresh signed scope. Use one customer ID per read. Leave other profiles' scopes as provisioned.

For Streamlit using `AGENT_AUTH_SOURCE=mongodb`, an authorized administrator manages `customer_ids` on both the owner and distinct reviewer records in the NexaAssist `staff_credentials` collection. Existing raw staff tokens are in the operator's private credential source, such as the retained `AGENT_PRINCIPALS` entries in `.env.deployed`. Atlas stores a verifier. The `app.manage_staff` importer inserts new principals and preserves the grants of existing records. [Staff credential setup](#mongodb-staff-credentials)

## Run the eight reads

Use the synthetic customer in the configured allowlist. The result contains `status_code`, `body`, and `headers`. Check the result's banking `status_code` even when the MCP call succeeds.

| Tool | What to verify |
| --- | --- |
| `get_customer_profile` | The returned profile belongs to the requested customer. |
| `list_accounts` | Deposit accounts and loans belong to the customer. Copy the owned account ID for transactions or an owned loan ID for a loan-specific request. |
| `get_kyc_status` | Current KYC status for the customer. |
| `get_bureau_summary` | The customer's synthetic bureau summary. |
| `get_income` | Disclosed income and verification status for the customer. |
| `list_applications` | Applications associated with the customer. An empty list is valid. |
| `list_transactions` | Up to the requested limit within the given dates and owned account. Supply `body.next_cursor` as `cursor` on the next call and keep the filters unchanged. |
| `get_case` | The owned case and its current status, notes and any escalation. |

The first six tools accept the same arguments.

```json
{"request":{"customer_id":"NXC-0010"}}
```

For `list_transactions`, September 2026 is a populated example for this training account.

```json
{
  "request": {
    "customer_id": "NXC-0010",
    "account_id": "NXA-100010",
    "from_date": "2026-09-01",
    "to_date": "2026-09-30",
    "limit": 5
  }
}
```

For `get_case`, use a case owned by this customer. `NXCASE-000001` is the existing training example. Use the newly returned case ID when verifying a new write.

```json
{"request":{"customer_id":"NXC-0010","case_id":"NXCASE-000001"}}
```

## MongoDB staff credentials

With `AGENT_AUTH_SOURCE=mongodb`, the Agent stores institution-scoped staff grants and one-way verifiers in the configured `staff_credentials` collection. Import the named keys from the operator's private profile with:

```sh
uv run --locked --no-sync --env-file .env.deployed python -m app.manage_staff
```

The importer preserves existing staff grants and disabled records. Revoke access by disabling the record. The Agent checks the current owner and reviewer grants before sending an approved operation.

## Run approved writes

Use NexaAssist's named owner and separate reviewer for case creation, transaction disputes, notes, escalation, and service requests. From the NexaAssist checkout, start the hosted profile with `make run-hosted ENV_FILE=.env.deployed`. Sign in, prepare the operation, review its exact details and evidence, then submit the distinct reviewer's decision. The Agent sends the approved call to Horizon over Streamable HTTP. [Local NexaAssist UI](http://127.0.0.1:8501)

For tool-level approval, including `escalate_case`, use the standalone checkout's local `app.mcp.claude_approved` client if installed. The client uses stdio locally and Streamable HTTP upstream. First run `uv run --locked --no-sync python -m app.mcp.horizon_login` in the same checkout to establish the encrypted OAuth session. Configure your desktop MCP client's local server to start `uv run --directory /absolute/path/to/nexa-banking-mcp --locked --no-sync python -m app.mcp.claude_approved`. With an interactive desktop and Tkinter available, the client prompts the operator to review the exact operation before every write. Escalation is available as a tool-level operation in this client.

| Tool | Approved use and verification |
| --- | --- |
| `create_case` | Prepare a synthetic case with customer, category, priority and summary. Expect banking status `201`. Save the returned `case_id`. |
| `add_case_note` | Supply the same customer's new case ID and exact note text. Expect `201` and a note ID. Fetch the case again to verify the note. |
| `escalate_case` | Supply the new case ID, reason, summary and preferred contact. Expect `201`. Fetch the case again to verify the escalation. The backend accepts one escalation per case. |
| `create_service_request` | Choose one supported request type and specify a loan when required. Expect `201` and a `RECEIVED` receipt. Completion is tracked separately. |

The five service-request types are `STATEMENT_COPY`, `CALLBACK`, `RE_KYC_REMINDER`, `INTEREST_CERTIFICATE`, and `OPT_IN_CIR_2026_07_PART_PREPAY`. The last two require an owned loan ID. The Agent also checks the applicable prepayment policy before proposing the opt-in. The [22-example JSON catalog](banking_inspector_examples.json) covers the original seven case categories, all seven escalation reasons and all five service-request types. The standalone bank also supports `TRANSACTION_DISPUTE`, which requires an owned posted `related_transaction_id`. Replace sample case IDs with the ID from the approved test case.

Use a fresh operation key for each new write. For uncertainty after submission, recover the existing saved run or retry the unchanged tool call with its original key, following the same approval workflow. A replay should return the original receipt.

### Test banking workflows in Streamlit

With an authorized synthetic owner signed in, enter these prompts in **Agent chat**. Use the case ID from a receipt to add a note or escalate. The USD example uses the expanded synthetic fixture and requires access to NXC-0037 for both the owner and reviewer.

| Use case | Prompt or action |
| --- | --- |
| Create case | `Prepare a NORMAL-priority COMPLAINT case for NXC-0010. Summary: QA only, test complaint about a delayed statement copy.` |
| View USD transactions | `List transactions for NXC-0037 on NXA-100037 from 2026-09-03 through 2026-09-03. Limit 10.` |
| Dispute a transaction | `Prepare a NORMAL-priority TRANSACTION_DISPUTE for NXC-0037 for transaction NXT-100037-0003. Summary: The customer reports a duplicate card debit.` |
| Add case note | `For NXC-0010, add this note to case <returned case ID>: "QA only: verified the synthetic case-note workflow."` |
| Create service request | `Prepare a CALLBACK service request for NXC-0010. QA only: verify the synthetic callback request workflow.` |
| Escalate case | `Escalate case <returned case ID> for NXC-0010 with reason COMPLAINT and preferred contact CALLBACK. Summary: The customer requests a human follow-up about the delayed statement.` |

For each Streamlit proposal, check the customer and exact contents, enter a distinct reviewer's credential, select **approve**, confirm the reviewed proposal, and select **Submit reviewer decision**. For a dispute, confirm the transaction ID before approving. For an escalation, confirm the case ID and check the receipt for the bank's service target.

### Connect Swagger to Horizon

1. Enable **FastMCP Gateway Authentication** and save in Horizon. The deployed endpoint should return HTTP 401 with a Bearer challenge to an unauthenticated MCP initialization. [Horizon authentication settings](https://horizon.prefect.io/mcp-pankaj/servers/nexa-banking-mcp/access/authentication)
2. From the standalone banking MCP checkout, run `uv run --locked --no-sync python -m app.mcp.horizon_login`. Complete the OAuth flow in the browser with a member account. The client stores the session in its encrypted local cache.
3. Run `uv run --locked --no-sync uvicorn app.mcp_demo:app --host 127.0.0.1 --port 18081`. Select **get_customer_profile**, **Try it out**, then **Execute** in Swagger. Use a customer from the configured scope. A write also requires its own approval. [Local Swagger](http://127.0.0.1:18081/docs)

The supported case changes are appending a note and applying a one-time escalation. The deployed API exposes no general edit for case category, priority or summary. Read the owned case with `get_case` after either change. [Deployed API docs](https://nexa-banking-api.onrender.com/docs)

**Chrome QA on 21 November 2026.** The disposable local stack produced case `NXCASE-000001`, note `NXNOTE-000001` and callback receipt `NXSR-000001` through Streamlit. After confirming that Streamlit left escalation unchanged, the localhost Streamable HTTP tool returned `NXESC-000001`, `ESCALATED`, and a 24-hour synthetic SLA. The case readback retained the note and escalation, and an unchanged retry returned the original receipt.

## Diagnose connection and tool errors

| Symptom | Check |
| --- | --- |
| HTTP `401` from Horizon | If Gateway Authentication is enabled, sign in to Horizon with the authorized browser profile and reconnect. |
| `A valid application-issued banking context is required` | Use the trusted Inspector launcher and reconnect with a fresh signed scope. Compare the configured backend URL and identity with the deployment if a fresh session still fails. |
| `Customer access is not authorized` | Check the signed allowlist and use an authorized synthetic customer. |
| `An exact application-issued write grant is required` | Use the approved write path with the exact arguments. Inspector's signed read-only session cannot submit the write. |
| Banking `404` | Verify the returned case or owned-resource ID. An unknown case is different from a tool-level authentication error. |
| `Token refresh failed: 404` | Verify the result of the tool call. If the request fails, renew OAuth with the client you are using and reconnect. |
| Requests fail after a quiet period | Check [Render readiness](https://nexa-banking-api.onrender.com/ready) and allow time for the free instance to wake. For a write with an uncertain outcome, keep the original operation key. |

## Live verification on 21 November 2026

| Check | Observed result |
| --- | --- |
| Deployment and backend | Horizon showed revision `3fb1a35` as live. Render `/health` and `/ready` both returned `200`. Render's private banking route returned `401` without its bearer token. |
| Gateway authentication | The Horizon dashboard showed **Disabled**. A client without a bearer token initialized and discovered all 12 tools. The unsigned `list_accounts` call returned an MCP tool error for missing signed application context. A separate call using the configured OAuth client without signed scope was also denied. |
| Eight read tools | All returned banking `200` with signed scope for `NXC-0010`. Each also returned structured output in Chrome Inspector 2.13.0. Two September transaction pages returned five distinct records each in the protocol test. A November query returned an empty page. The known case resolved and an unknown case returned banking `404`. |
| Validation and scope | An invalid context signature, an out-of-scope customer, a foreign account, an invalid cursor, inverted dates, an excessive limit and an unknown field were all rejected. All 22 catalog payloads validated against the live tool schemas. |
| Four write tools | Live discovery and schema validation passed. The standalone MCP and approval suites passed 66 local tests, including exact grants, approval, replay and rejection. Successful approved writes against this deployment still require a live test with the operator. |

The HTTP transport returned `200` for the unsigned tool request because it carried an MCP response. The response's `isError: true` recorded the application denial. Keep this distinct from the `status_code` inside a successful banking result. [Streamable HTTP protocol](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) · [Horizon authentication settings](https://horizon.prefect.io/mcp-pankaj/servers/nexa-banking-mcp/access/authentication)

## Acceptance checks on 1 December 2026

| Surface | Result |
| --- | --- |
| Local standalone MCP and MongoDB replica set | The six customer lookup tools matched fixture data for all 48 customers. Transaction reads matched the expected September statement rows for all 50 deposit accounts, including empty results, pagination and currency. Scenarios included duplicate UPI and card debits, a returned check, a merchant refund, and re-KYC and loan follow-up. |
| Local case and service workflows | All eight case categories, seven escalation reasons and five service-request types passed. The duplicate card dispute linked an owned posted debit, retained its note after escalation and returned the original receipts on unchanged retries. Cross-customer scope, a foreign account, a foreign loan, a missing write grant, malformed filters, changed replay arguments and duplicate escalation were rejected. The replica set integration test also passed restart and concurrent retry checks. |
| Hosted Horizon and Render | All eight signed reads passed for the configured `NXC-0010` scope. Horizon advertised all 12 tools and the new transaction-dispute schema. Render health and readiness returned `200`. Hosted mutations and reads outside the configured scope remain unverified. |
| Chrome Streamlit | A distinct QA reviewer approved the synthetic complaint `NXCASE-000009`, follow-up note `NXNOTE-000002`, and callback `NXSR-000006`. The NexaHome answer quoted ₹7,50,00,000. Escalation returned unavailable in the chat. |
| Compatibility findings | Streamlit returned `503` for the duplicate USD debits because its strict transaction model rejects the bank's `currency` field. The NexaAssist case model also rejects `TRANSACTION_DISPUTE` and `related_transaction_id`. The local hosted Swagger example returned `503` because Horizon did not issue an OAuth challenge. |
| Repository checks | NexaAssist `make check-full` passed with 1,191 tests, 89.94% application coverage, 100% changed-line coverage and zero new Semgrep findings. The legacy mock bank contract passed 22 tests. The standalone bank passed 87 tests at 100% application coverage. |

### Retest after the Streamlit and OAuth fixes

| Surface | Result in existing Chrome |
| --- | --- |
| USD transactions | Streamlit returned both $84 debits for NXC-0037 on 3 September 2026. |
| Transaction dispute | A distinct QA reviewer approved the dispute for `NXT-100037-0003`. The synthetic bank created `NXCASE-000001` and retained the exact transaction ID. |
| Escalation and note | The bank returned escalation `NXESC-000001` with a 24-hour service target and note `NXNOTE-000001`. Case readback confirmed `ESCALATED` and retained both records. |
| Standard case and service request | The bank created loan enquiry `NXCASE-000002` and returned a `RECEIVED` callback receipt `NXSR-000001`. |
| RAG | The NexaHome lookup returned ₹7,50,00,000 for 15 November 2026 and cited the NexaHome Loan Policy. |
| Hosted Swagger | After enabling Gateway Authentication and refreshing the encrypted OAuth session, all eight reads returned HTTP 200 for the configured NXC-0010 scope. An anonymous MCP initialization returned HTTP 401 with a Bearer challenge. The write retest used the disposable local bank over Streamable HTTP. |
