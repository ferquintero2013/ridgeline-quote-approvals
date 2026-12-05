# Ridgeline Quote Approvals

## Repository

https://github.com/ferquintero2013/ridgeline-quote-approvals

A Python service that takes the draft quotes produced by the extraction team, prices them from the reporting database, checks stock through the stock API, and routes each quote for human approval. It keeps a complete audit trail and never writes to SAP.

## How to Run

Requires Python 3.11+ (developed on 3.14). Every command runs from the repository root.

**Install**

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

**1. Start the stock API mock** (terminal 1; by default 10% of calls fail with 503, which the service retries):

```bash
python data/mock_stock_api.py
```

**2. Process the sample drafts** (terminal 2). This writes `outputs/routing_results.json` and stores quotes, approval steps and the audit log in `ridgeline.db`:

```bash
python scripts/process_drafts.py --fresh      # --fresh: start from an empty local database; -v: show retries
```

Expected:

```
draft      status                    net   disc% approver  flags
DQ-24101   specialist_only        435.23    8.00 -         -
DQ-24102   approver_required      132.46   18.00 U01       -
DQ-24103   approver_required      728.80   26.22 U05       1
DQ-24104   approver_required     2191.00   30.00 U05       1
DQ-24105   specialist_only        471.20    5.00 -         1
DQ-24106   approver_required    47652.00    5.00 U04       -
DQ-24107   approver_required      456.54   15.38 U01       1
DQ-24108   specialist_only       1517.40   10.00 -         1
DQ-24109   approver_required     1409.86   18.36 U04       2
DQ-24110   duplicate              132.46   18.00 -         dup of DQ-24102
```

**3. Start the API** (interactive docs at http://127.0.0.1:8000/docs):

```bash
uvicorn app.main:app --reload
```

**4. Run the tests** (118 tests: pricing, stock retries, every approval tier, backups, duplicates, workflow, roles, audit, and the full sample run):

```bash
pytest -q
```

**Demo walkthrough** (with the API running; on Windows PowerShell use `curl.exe`). Every `/quotes` call identifies the user with `X-User-Id`, using the IDs in `data/reporting_db/approvers.csv`.

```bash
curl -X POST 127.0.0.1:8000/drafts/process                        # ingest (idempotent per draft_id)
curl -H "X-User-Id: U01" "127.0.0.1:8000/quotes?actionable=true"  # nothing for U01 yet: specialist review comes first
curl -X POST -H "X-User-Id: U01" 127.0.0.1:8000/quotes/DQ-24102/approve   # 403: needs a specialist
curl -X POST -H "X-User-Id: S02" 127.0.0.1:8000/quotes/DQ-24102/approve   # specialist review -> pending_approver
curl -X POST -H "X-User-Id: U03" 127.0.0.1:8000/quotes/DQ-24102/approve   # 403: only the routed approver (U01)
curl -X POST -H "X-User-Id: U01" 127.0.0.1:8000/quotes/DQ-24102/approve   # manager approves -> pending_specialist_release
curl -X POST -H "X-User-Id: S01" 127.0.0.1:8000/quotes/DQ-24102/approve   # final release -> approved
curl -X POST -H "X-User-Id: S01" 127.0.0.1:8000/quotes/DQ-24102/approve   # 409: already approved
curl -H "X-User-Id: S01" 127.0.0.1:8000/quotes/DQ-24102/audit             # who, what, when, status before/after
curl -H "X-User-Id: S01" 127.0.0.1:8000/quotes/DQ-24106                   # routing chain U02 (out) -> U04, stock notes
```

To see an outage, restart the mock with every call failing (`MOCK_FAILURE_RATE=1 python data/mock_stock_api.py`; PowerShell: `$env:MOCK_FAILURE_RATE="1"; python data\mock_stock_api.py`) and rerun step 2. Every quote is flagged `stock unavailable after retries` and still routed.

**Configuration.** Everything has a working default. `.env.example` lists the optional variables: `STOCK_API_URL`, `REPORTING_DB_DIR`, `DATABASE_PATH`, `RULES_PATH`, `DRAFTS_PATH`, `OUTPUT_PATH`, `PROCESSING_NOW`. `PROCESSING_NOW` defaults to `2026-10-12T09:30:00-05:00`, the "current time" the approval policy specifies; set it to an empty value to use the real clock.

## Approach

**The one decision that matters most: route on the effective discount, not the proposed one.** The extraction team proposes a discount, but contract prices stack with it. DQ-24103 proposes 22% (regional manager), yet after contract pricing the effective discount against list price is 26.22%, which needs the VP. DQ-24107 proposes 12% (specialist only) and lands at 15.38% (regional manager). Routing on the proposed number would let margin out without the right approval, and that is exactly the risk this approval step exists to control. The service computes `1 - net total / list total` (policy rule 6) and routes on that unrounded value.

**Flow.** `scripts/process_drafts.py` and `POST /drafts/process` both call `QuoteService.process` (`app/service.py`). That validates drafts (`app/models.py`) and runs `Pipeline` (`app/pipeline.py`) in this order: price → stock → flags → duplicate check → route. It then stores each quote with its approval steps and audit rows (`app/store.py`).

**Pricing** (`app/pricing.py`, reading `app/reporting.py`)
- Each line uses the customer's contract price if it is valid today (dates inclusive), otherwise the list price. The proposed discount is applied on top.
- These cases are flagged for the specialist and never silently "fixed":
  - an expired contract (falls back to list price)
  - a contract that hasn't started yet
  - a discontinued part (with its replacement)
  - a part missing from the reporting data
  - a unit that differs from the catalog's
  - an unknown customer
  - a reporting export older than 36h
- Money uses `Decimal` and is rounded once, at the end. Rounding each line first would turn DQ-24101's 435.23 into 435.36 and could move a quote across a threshold.

**Stock** (`app/stock_client.py`, `app/stock_checks.py`)
- One batch call covers every part in the run (chunks of 50, the API's limit).
- Line flags: not found in the stock API, out of stock in all warehouses, reading older than 24h.
- A quantity that no single warehouse can fill, or that is above total stock, becomes a stock note shown to the reviewer, not a flag, because policy rule 9 only covers parts that are out of stock everywhere.

**Routing** (`app/routing.py`)
- Tiers are evaluated top down, and the first match wins:
  - effective discount above 25% → VP of Sales
  - above 15%, or net total of $25,000 or more → regional manager for the customer's region
  - otherwise → specialist only
- An approver who is out of office today is replaced by their `backup_approver_id`, following the chain (DQ-24106 and DQ-24109: U02 is out, so U04).
- A backup with less authority is never used, a loop in the chain is caught, and an approver who is out with no backup (the VP has none) stays assigned with an escalation flag. A quote is never routed down.
- Lines with extraction confidence below 0.85 are flagged.

**Human approval, three steps.** Policy rule 1 says a specialist gives the final approval on every quote, and the routing table puts the manager or VP after specialist review:

```
pending_specialist_review → pending_approver → pending_specialist_release → approved
```

- Specialist-only quotes are reviewed and released in one action. `specialist_only` in the output is a routing result, not an approval: every quote, including those, waits for a person.
- `approved` means ready to send. Nothing reaches a customer from any other status.
- Before the final release the quote is repriced against the current export. If a price changed, the release is blocked, the quote is rerouted and goes back to review (rule 2: no price change without a person approving it).

**Where the approval rules live.** `config/approval_rules.yaml` holds:
- the tiers and thresholds, keyed by role rather than by person
- the confidence and staleness limits
- the duplicate window
- the stock retry policy
- authority ranks

The service reloads the file when it changes, rejects an invalid edit and keeps the last good rules, and stamps every quote with the rules version. People, regions, backups and out-of-office dates come from `approvers.csv` in the nightly export, so staffing changes need no change here at all.

**Data store.** SQLite (`ridgeline.db`) with three tables: `quotes`, `approval_steps`, and `audit_log`, which triggers make append-only. In production this would be managed Postgres (backups, point-in-time recovery) with the same schema.

**What is stubbed, why, and what production would do**

| Stubbed | Why | Production |
|---|---|---|
| Extraction service feed: drafts are read from `data/draft_quotes.json` or posted to `/drafts/process` | Another team owns it | That team publishes drafts to a queue or calls the endpoint with a service identity. Ingest is idempotent per `draft_id`. |
| SAP | Writing to SAP is out of scope (months of approvals) | Nothing writes to SAP. Data arrives only through the nightly reporting export, read-only. |
| Stock API: `data/mock_stock_api.py` | Ridgeline IT owns the real one | Same client against the real URL (`STOCK_API_URL`), behind the internal gateway |
| Editing a quote: `PATCH /quotes/{id}` returns 501 | Allowed by the brief | The edit records field-level before/after values in the audit log, reprices, rechecks stock, reroutes under the current rules, supersedes earlier approvals and returns the quote to specialist review. The version bump makes stale approvals fail with 409. The pieces exist: `price_quote`, `route`, `Store.transition(reset_steps=...)`. |
| Authentication: trusted `X-User-Id` header | A simple check was asked for | SSO (OIDC). See Reliability. |
| Sending the approved quote to the customer, and notifications | Out of scope; the audit log records the release | Outbox → email or CRM integration, plus Teams/email notifications when a quote is waiting on someone |
| Fixed clock (`PROCESSING_NOW`) | The policy fixes "now" for the sample | Real clock, with "today" in `America/Chicago` via `zoneinfo`. Today the business date comes from the timestamp's `-05:00` offset, because this Windows Python has no tz database. |
| SQLite | Enough for one instance | Postgres |

## Reliability

**Stock API down or slow**
- Every call has a 2s timeout.
- Only temporary failures are retried: 429, 502, 503, 504, timeouts and connection errors. A 400, 404, 500 or malformed body is not retried, because asking again would not change the answer.
- Up to 4 attempts, with waits that double (0.5s → 1s → 2s) plus random jitter. The server's `retry_after_seconds` is honoured, and total waiting is capped at 10s, all configurable in the rules file.
- When retries run out, the parts are marked unavailable and the quote gets `{"line": null, "reason": "stock unavailable after retries"}`, or a per-line flag if only some parts failed. Stock is never guessed and the quote is never blocked: it routes normally and waits for a specialist, who confirms stock before releasing it.
- Because one batch covers the whole run, an outage costs one retry budget (about 6–10s), not one per quote.
- The audit log records the attempts and errors.
- Tested with mocked failures, against the real mock at a 50% failure rate, and with a stopped server.

**Stale data**
- A stock reading older than 24h gets a line flag (DQ-24104 line 1 and DQ-24109 line 6 are 49.5h old).
- A reporting export older than 36h gets a whole-quote flag on every quote ("confirm prices"). A day-old export is normal for a nightly job and is accepted: the sample export is 31.5h old, so it is not flagged.
- Stale data is flagged for a person and never blocks routing.
- `GET /health` reports the export's age.

**Duplicates** (policy rule 11)
- A draft with the same `rfq_id` and the same lines (part, quantity, unit; order and descriptions ignored) as a draft received in the previous 24h gets `status: duplicate` and `duplicate_of` pointing at the original (DQ-24110 → DQ-24102, "resubmitted by extraction service after a timeout").
- No approval request is created for a duplicate, and the detection is audited.
- Drafts are compared in `created_at` order, so arrival order doesn't matter.
- Resubmitting the same `draft_id` is idempotent: the stored quote is kept, and the resubmission is audited.

**Double approvals (built)**
- Every state change is a conditional `UPDATE ... WHERE status = ? AND version = ?` inside a transaction with its audit row.
- If two people act at once, one wins and the other gets 409. A finished quote can't be approved again, and no step can be skipped.

**Lost quotes (explained, not built)**
- Ingest is idempotent per `draft_id`, so the extraction service can safely retry, which is exactly what produced DQ-24110.
- In production, drafts would arrive on a durable queue (at-least-once delivery, dead-letter queue). A quote and its outbox message would be written in the same transaction, so an approved quote is always handed to the sender, which retries.
- A nightly reconciliation would compare the extraction service's draft IDs with stored quotes and alert on gaps.
- An alert would also fire on quotes stuck in a status longer than the target time.

**Roles**
- The `X-User-Id` header is resolved against `approvers.csv`. Missing or unknown → 401.
- Specialist review and release: any user with the `quote_specialist` role. The step is assigned to the preparer, or their backup, but specialists work as a pool.
- The approver step: only the routed approver (backup already applied). Anyone else → 403, including other managers and the VP.
- Production: SSO (OIDC) through Ridgeline's identity provider. The user and roles come from verified token claims at the API gateway, never from a client header. The approver directory and out-of-office dates would sync from the identity provider and calendars, and authorization would be re-checked at action time.

## Production

```mermaid
flowchart LR
    subgraph Upstream
        EX["Extraction service<br/>(RFQ to draft)"]
    end
    subgraph Ridgeline network
        Q[["Draft queue<br/>(durable, DLQ)"]]
        subgraph QA["Quote Approvals service (containers, 2+ replicas)"]
            API["REST API + workflow"]
            W["Ingest worker<br/>price / stock / route"]
            OB["Outbox sender"]
        end
        PG[("Postgres<br/>quotes, steps, audit")]
        RULES["Rules admin<br/>(versioned, effective-dated)"]
        RDB[("Reporting DB replica<br/>nightly from SAP")]
        STOCK["Stock API<br/>(hourly)"]
        IDP["SSO / IdP"]
        MON["Metrics, logs, traces<br/>dashboards + alerts"]
    end
    SAP[("SAP ERP<br/>system of record")]
    USERS["Specialists, managers, VP<br/>(web / Teams)"]
    CUST["Customer email / CRM"]

    EX -->|draft JSON| Q --> W
    W -->|read-only SQL user| RDB
    W -->|HTTP, retries + timeout| STOCK
    W --> PG
    API --> PG
    RULES --> PG
    USERS -->|OIDC token| API
    API -.->|verify| IDP
    API -->|notify approver| USERS
    OB -->|approved quotes only| CUST
    PG --> OB
    SAP -->|nightly export| RDB
    QA -.-> MON
    QA -. "no writes, ever" .-x SAP
```

**1. Deployment, and connecting without writing to SAP**
- The service ships as a container image deployed to Ridgeline's existing container platform (Kubernetes or a managed app service) inside the private network, with 2+ replicas behind the internal API gateway (TLS, SSO). CI runs the tests, then promotes the image dev → staging → prod.
- It reads the reporting database replica with a read-only SQL login and calls the stock API through the gateway. It has no SAP credentials, no network route to SAP and no SAP client library. SAP writes are impossible by design, not just avoided.
- Its own state lives in managed Postgres. Secrets come from the platform's secret store; `.env` is never committed.
- Approved quotes go out through the outbox to email or CRM. Recording a won order in SAP stays the existing manual process.

**2. Monitoring**
- **Time from draft to approval** (the business metric): p50 and p95, by tier and by approver, against today's 4–6h baseline. Also time spent in each step, the age of the oldest waiting quote per approver, and the share of quotes approved within 1h.
- **Volumes:** quotes by tier, flags by reason (low confidence, stale data, stock unavailable), backup routings, escalations (approver out with no backup), duplicates, rejections, reprices blocked at release.
- **Dependencies:** stock API success, retry and unavailable rates and latency; reporting export age; rules-reload errors.
- **Service health:** API error rates (4xx/5xx), latency, queue depth and dead-letter count.
- **Alerts:**
  - reporting export older than 36h
  - stock unavailable for more than 5% of quotes in an hour
  - a quote waiting on one approver for more than 2h (nudge, then escalate)
  - a VP or other approver out with no backup
  - dead-letter messages
  - any 5xx spike

**3. Changing approval rules without a code release**
- Today: edit `config/approval_rules.yaml`. It is reloaded live, validated (an invalid file is rejected), and each quote records the rules version that routed it.
- Production: the same rules stored as versioned, effective-dated rows in Postgres, edited through a small admin screen by Sales Operations. Each change needs four-eyes approval, is audited, and comes with a dry run ("these 37 quotes from last month would have routed differently").
- People, regions, backups and out-of-office dates already come from data (the export, later the identity provider and calendars), not from code.

**4. With two more weeks**
1. **Approve where approvers already work:** a Teams/email notification with approve and reject buttons and a mobile-friendly review page. This attacks the 4–6h wait directly, more than any backend work.
2. SLA nudges and automatic escalation for quotes waiting too long.
3. Implement quote editing (reprice, reroute, supersede approvals) and an "accept substitute part" action for discontinued and not-found parts.
4. Production hardening: Postgres, the draft queue plus outbox, SSO, out-of-office synced from calendars, the metrics dashboard, and a load test at 10× today's 400 RFQs a week.
5. Pilot with one region, comparing draft-to-approval time against the baseline before rolling out.
