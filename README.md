# RiskWise on AWS: Multi-Agent Supply Chain Risk Analysis

An AWS-native rebuild of **RiskWise**, the supply-chain risk system that won *Best Overall* at Microsoft's
AI Agents Hackathon 2025 ([original entry](https://github.com/microsoft/AI_Agents_Hackathon/issues/526)).
The original ran on Azure AI Agent Service + Semantic Kernel + Bing grounding + Azure SQL. This version
keeps the four-agent design and runs it on **LangGraph + Amazon Bedrock + ECS Fargate + RDS PostgreSQL
(pgvector) + DynamoDB + S3 + CloudFront + EventBridge + SNS + CloudWatch**, deployed with **AWS CDK**.

## The problem

Large capital projects (data centers, battery plants, refineries) depend on long-lead equipment such as
transformers, switchgear and process lines, ordered 6–12 months ahead from factories around the world.
**Expeditors** are the people who chase those orders. Today they piece risk together by hand from
spreadsheets of ETAs, vendor emails and the news. Two kinds of risk get missed:

1. **Schedule risk.** An ETA slips past the required-on-site date, and nobody connects it to the critical path until it's too late.
2. **Political & trade risk.** A tariff, export control, sanction or port strike in the *manufacturing country* threatens delivery before any ETA changes.

RiskWise watches both continuously. It re-scans the portfolio on a schedule, alerts when something
escalates, and turns everything into one explainable, cited risk report. It supports the expeditor; it
doesn't replace their judgment.

## Architecture

```
                    AWS WAF ─► CloudFront (HTTPS)       Cognito (sign-in, MFA)
                 ┌───────────┴─────────────┐
          /*  →  S3: Next.js dashboard      /api/*  →  ALB (CloudFront address ranges + secret header only)
                                                         │
                                            ECS Fargate: FastAPI + LangGraph
                                                         │
   router ── general ──► ASSISTANT_AGENT (RAG over memory) ─────────────────────────────► answer
     │
     ├─ schedule ─► SCHEDULER_AGENT ──────────────────────────────► REPORTING_AGENT ─► answer + DOCX
     └─ full ─────► SCHEDULER_AGENT ─► POLITICAL_RISK_AGENT ─► REPORTING_AGENT
                          │                    │                       │
                    RDS equipment       GDELT news + memory      S3 (DOCX), RDS (history,
                                        trend (pgvector)         memory), DynamoDB (sessions)

   EventBridge cron ─► Fargate task `python -m app.jobs.rescan` ─► compare with last scan ─► SNS alert
   CloudWatch: JSON logs · EMF metrics per agent · dashboard · 5xx alarm ─► SNS
```

| Agent | Responsibility | Uses an LLM? |
|---|---|---|
| `router` | Whole-word keyword rules pick the path. The LLM is asked only when the rules can't tell, and its answer is validated | fallback only |
| `ASSISTANT_AGENT` | Help, plus **RAG**: answers "what did we find before?" from vector memory, with dates | yes (memory/template fallback) |
| `SCHEDULER_AGENT` | Loads schedules, computes variance, delay probability, risk score; ranks country exposure | **no**, the math must be exact |
| `POLITICAL_RISK_AGENT` | Per manufacturing country: fetch news, LLM rates likelihood 1–5 using **only the numbered articles**, cites them; compares with the last assessment for a **trend** | yes (keyword heuristic fallback) |
| `REPORTING_AGENT` | Merges scores, writes actions without an LLM, LLM writes the executive summary, exports DOCX, saves history and memory | summary only |

### Risk matrix (`backend/app/risk/matrix.py`)

`score = Likelihood (1–5) × Impact (1–5)`. **Impact** is equipment criticality.
Levels: 1–4 Low · 5–9 Medium · 10–14 High · 15–25 Critical. Overall item risk = `max(schedule, political)`.

* **Schedule likelihood:** `variance = ETA − required_on_site` (a stale ETA is pushed to today), then
  `P(slip exceeds the 7-day schedule float) = 1 / (1 + e^(−(variance − 7)/5))`, bucketed into 1–5.
  On time is about 20%, 3 days late about 31%, a week late 50%, two weeks late about 80%. Small slips show up as
  "Minor Delay" without flooding the dashboard with Critical items.
* **Political likelihood:** the agent's 1–5 rating for the manufacturing country, clamped and
  citation-checked against the actual article list.

The LLM never produces a number that ends up in the matrix unchecked. If Bedrock is down or returns junk,
every agent falls back to deterministic logic, so the pipeline still produces a report.

### Long-term memory (pgvector)

Every run stores country assessments, report summaries and news headlines in `memory_chunks` with an
embedding (**Amazon Titan Text Embeddings V2**, 256 dims). On RDS the column is a native pgvector
`vector(256)` searched with the `<=>` cosine operator; locally it falls back to SQLite + Python cosine. Each
row records which embedding model produced it, so vectors from different models never get compared. Memory
powers three features:
* the assistant's RAG answers,
* the political agent's **trend** (↑ rising / → stable / ↓ easing vs. the previous assessment),
* `GET /api/memory/search` for semantic search over past findings.

### Scheduled re-scan & alerting

`app/jobs/rescan.py` runs the full analysis for the whole portfolio, diffs it against the previous scan, and
publishes an **SNS** alert listing only items that **escalated** into High/Critical. In AWS it runs as an
**EventBridge-scheduled ECS Fargate task** using the same container image as the API. This avoids a second
deployment artifact, and also avoids the NAT gateway a VPC Lambda would need to reach RDS, Bedrock and the internet.

### Observability & evals

* **Logs:** `LOG_FORMAT=json` gives one JSON object per line, including the full agent trace per run (queryable in Logs Insights).
* **Metrics:** `METRICS_ENABLED=true` prints CloudWatch **Embedded Metric Format**, which becomes
  `RiskWise/AgentLatencyMs[Agent]`, `RunLatencyMs[Intent]`, `Runs[Intent,Outcome]` and `SevereItems` with
  no SDK calls or extra IAM permissions. CDK builds a CloudWatch dashboard from them, plus an ALB 5xx alarm that goes to SNS.
* **Evals** (`backend/evals/`): router accuracy over labelled queries, political-agent likelihood bands and
  citation precision/recall, and an optional **LLM-as-judge** faithfulness check (`--judge`). CI gates on thresholds.

## Security

| Layer | What it does |
|---|---|
| **Sign-in** (`backend/app/auth.py`) | Cognito user pool, invite-only, authenticator-app MFA. The API runs the OAuth code + PKCE flow and keeps the token in an `HttpOnly`, `Secure`, `SameSite=Lax` cookie, so page scripts never see it. Sessions last 4 hours |
| **Access control** | Every route except health and sign-in needs a session, checked on the router so a new route can't be left open. Chat history is stored per user. API docs are off in AWS |
| **Cross-site requests** | Writes and WebSocket handshakes from any other origin are refused |
| **Abuse and cost** | WAF: per-IP rate limits and AWS managed rules. API: 10 chats a minute, 200 a day and 6 scans an hour per user |
| **Network** | The load balancer admits only CloudFront's address ranges plus a secret header. The database sits in isolated subnets, and its TLS certificate is verified |
| **Database** | The API uses a login that can read and add rows, nothing else. The owner's password reaches only a short-lived migration container (`app/jobs/migrate.py`) |
| **Permissions** | Bedrock calls are limited to the chat and embedding models in use. The API can't publish alerts, and the rescan job can't read reports or sessions |
| **Prompt injection** (`backend/app/safety.py`) | News headlines are treated as hostile: instruction-like ones are dropped, the rest are marked as data in the prompt, and links, images and HTML are stripped from what the model writes |
| **Browser** | Content-Security-Policy, HSTS, no framing |
| **Supply chain** | Python packages pinned with hashes, npm lockfile, weekly Dependabot updates, `pip-audit`, `npm audit` and `bandit` in CI |

The headline filter is a pattern match, so a carefully worded one can get through. That's why the other layers don't
rely on it: a model can only return a 1-5 rating, plain text and citations to articles that exist.

## Run locally (no AWS account needed)

Backend (terminal 1):

```powershell
cd backend
python -m venv ..\.venv
..\.venv\Scripts\python -m pip install -r requirements-dev.txt
..\.venv\Scripts\python -m pytest -q
..\.venv\Scripts\python -m evals.run_evals
..\.venv\Scripts\uvicorn app.main:app --reload --port 8080
```

Dashboard (terminal 2):

```powershell
cd frontend
npm install
npm run dev
```

Open http://localhost:3000, click **Run new scan**, then try **Ask RiskWise**. The API docs are at
http://localhost:8080/api/docs. To run the scheduled job by hand: `python -m app.jobs.rescan` (in `backend/`).

With Postgres + pgvector and DynamoDB Local instead of SQLite/in-memory:

```powershell
docker compose up --build
```

## Deploy to AWS

Prerequisites: Docker running, Node 18+, and short-lived AWS credentials from `aws login` (AWS CLI 2.32+; no access
keys to store). For local Bedrock calls, boto3 also needs `pip install "botocore[crt]"` to read that login. Amazon's own
Bedrock models (`us.amazon.nova-pro-v1:0`, `amazon.titan-embed-text-v2:0`) need no access request in commercial regions.

```powershell
cd frontend
npm run build
cd ..\infra
pip install -r requirements.txt
npx aws-cdk@2 bootstrap
npx aws-cdk@2 deploy -c alertEmail=you@example.com -c adminEmail=you@example.com
```

Deploy to **us-east-1**: AWS only accepts WAF rules for CloudFront there. Cognito emails `adminEmail` a temporary
password. At first sign-in you choose a new one and scan a QR code with an authenticator app. To invite someone else:

```powershell
aws cognito-idp admin-create-user --user-pool-id <UserPoolId output> --username them@example.com --user-attributes Name=email,Value=them@example.com Name=email_verified,Value=true
```

Outputs include `SiteUrl` (the dashboard). Confirm the SNS subscription email to receive
alerts. Settings such as `bedrockModelId`, `newsProvider` and `rescanSchedule` can be overridden with
`-c key=value` (see `infra/cdk.json`). Tear down with `npx aws-cdk@2 destroy`. The reports bucket and an RDS
snapshot are kept on purpose; delete them by hand if you don't need them.

**Encrypting the last hop.** CloudFront reaches the load balancer over HTTP unless you own a domain, because AWS
can't issue a certificate for a load balancer's own name. With a domain, request an ACM certificate for a name such as
`origin.example.com`, deploy with `-c originDomainName=origin.example.com -c originCertificateArn=<arn>`, and
point that name at the `LoadBalancerDns` output with a CNAME.

**What it creates:** VPC (2 AZs, no NAT), RDS PostgreSQL 17 `db.t4g.micro` (isolated subnets, credentials in
Secrets Manager), DynamoDB (TTL), S3 reports bucket, ECS cluster with the API service behind an ALB and the
scheduled rescan task, CloudFront + S3 site (OAC), WAF web ACL, Cognito user pool, SNS topic, CloudWatch dashboard and alarm, least-privilege IAM.
Expect roughly **$50–75/month** while running (ALB, RDS, Fargate, and about $10 for WAF), plus Bedrock usage.

## Configuration

All settings are environment variables. See [`backend/.env.example`](backend/.env.example). Every AWS service has a
local fallback (`mock` LLM, `hashing` embeddings, `fixture` news, `memory` sessions, `local` reports,
SQLite), so tests and demos run offline.

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/chat` | Ask a question; returns markdown answer, intent, agent trace, report id |
| WS | `/api/ws/chat` | Same, streaming `agent_start` / `agent_update` / `final` events |
| GET | `/api/dashboard` | Latest portfolio-wide report |
| POST | `/api/scan` | Run a portfolio scan now (no alerts) |
| GET | `/api/reports`, `/api/reports/{id}`, `/api/reports/{id}/docx` | History, JSON, Word document |
| GET | `/api/memory/search?q=&kind=` | Semantic search over past findings |
| GET | `/api/equipment`, `/api/status` | Data and configured providers |
| GET | `/api/auth/login`, `/api/auth/callback`, `/api/auth/me` | Sign-in (public) |
| POST | `/api/auth/logout` | Sign-out (public) |
| GET | `/api/health` | Load balancer check (public) |

## Azure → AWS mapping

| Original (Azure) | This build (AWS) |
|---|---|
| Azure AI Agent Service + Semantic Kernel strategies | LangGraph state machine (`backend/app/agents/graph.py`) |
| Azure OpenAI | Amazon Bedrock Converse API (Nova / Claude / Llama, set by config) |
| Grounding with Bing Search | Pluggable `NewsProvider` (GDELT) |
| Azure SQL | Amazon RDS for PostgreSQL + pgvector |
| Azure Blob Storage | Amazon S3 |
| Streamlit dev UI + React/Next.js frontend | Next.js static dashboard on S3 + CloudFront |
| Spire.Doc | python-docx |
| *(none)* | DynamoDB sessions, EventBridge re-scans, SNS alerts, CloudWatch EMF metrics, evals, CDK |

## Project layout

```
backend/
  app/main.py            FastAPI: REST + WebSocket under /api
  app/auth.py            Cognito sign-in and session cookie
  app/safety.py          prompt-injection defences
  app/ratelimit.py       per-user limits
  app/agents/            router, assistant (RAG), scheduler, political, reporting, LangGraph graph
  app/risk/matrix.py     scoring (pure functions)
  app/storage/           SQLAlchemy models (RDS), pgvector memory, DynamoDB sessions, S3 reports
  app/jobs/              scheduled rescan + SNS notifier, database migration
  app/observability.py   JSON logging + CloudWatch EMF
  evals/                 router / political / LLM-judge evals
  tests/                 74 tests: matrix, routing, API + WebSocket, auth, limits, injection, memory, rescan, database rights
frontend/                Next.js 15 dashboard: overview + map, live agent chat, report history
infra/                   AWS CDK (Python) stack
.github/workflows/ci.yml tests (SQLite + Postgres/pgvector), evals, frontend build, infra tests, image smoke test, security scans
```

### Updating dependencies

Edit `requirements.in` or `requirements-dev.in`, then regenerate the pinned files (in `backend/`, and the same in `infra/`):

```powershell
pip install uv
uv pip compile --universal --python-version 3.13 --generate-hashes requirements.in -o requirements.txt
uv pip compile --universal --python-version 3.13 --generate-hashes -c requirements.txt requirements-dev.in -o requirements-dev.txt
```

## Known limitations

* Every signed-in user sees every report. There are no roles or per-project permissions.
* Signing out clears the browser's cookie, but a copied token stays valid until it expires (4 hours at most).
* Per-user limits are counted in memory, which is right for the single API task this deploys. Move them to DynamoDB before adding tasks.
* GDELT is free but rate-limited (about 1 request per 5 s); the agent falls back to sample headlines when throttled.
  A commercial news API would slot in behind `NewsProvider`.
* Without a domain, the CloudFront-to-ALB hop is HTTP (see "Encrypting the last hop").
