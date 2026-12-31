# IncidentIQ

**An agentic incident root-cause analysis system.** When a production alert fires, IncidentIQ investigates it on its own: it reads metrics, logs, deploys and the service dependency graph through MCP tools, works out which service the problem starts in and why, backs every claim with evidence, and proposes a fix (rollback or restart) that runs **only after a human approves it**.

Built with **LangGraph**, **MCP**, **Neo4j Graph RAG**, **Prometheus**, **guardrails** (Presidio + Llama Prompt Guard 2), **Redis**, **Streamlit** and **Langfuse**, and tested against a mock e-commerce system that it breaks on purpose.

**Results:** 16 of 16 evaluation runs correct across 8 failure scenarios (right root cause and right fix), **0 wrong fixes offered**, median **52 s** from alert to root cause. [Details](#evaluation)

## Demo

![IncidentIQ demo: an alert is investigated, the fix is approved and applied](docs/demo/incidentiq-demo.gif)

*Shown at 3x speed. More in the [screenshots](docs/screenshots).*

<details>
<summary><b>▶ Watch the full 1.5-minute demo</b></summary>

https://github.com/user-attachments/assets/40e34f42-9974-4705-ac9a-ef21ef53bbc4

</details>

---

## Why

When an alert says *"gateway is slow"*, the gateway is usually not the problem. Something it depends on is: a bad deploy three services away, a cache that went down, a config change. An on-call engineer then spends the first part of the incident jumping between dashboards, logs and deploy history to find where the problem actually starts.

IncidentIQ does that first investigation automatically, and is built to be trusted:

- **Every claim cites evidence** returned by a real tool, and a deterministic verifier rejects conclusions that aren't backed by it.
- **The LLM never gets write access.** It can only suggest a fix; the graph pauses and a human decides.
- **It says "I don't know"** when nothing is actually wrong, instead of inventing a root cause.

---

## Architecture

```mermaid
flowchart LR
    subgraph shop["Mock e-commerce system (Docker)"]
        LOAD[load generator] --> GW[gateway] --> ORD[orders]
        ORD --> PAY[payment]
        ORD --> INV[inventory] --> RED[(redis)]
        ORD --> NOT[notification]
        ORD --> DB[(sqlite)]
    end

    shop -- metrics --> PROM[Prometheus]
    shop -- JSON logs --> LOGS[(log files)]
    PROM -- alert rules --> AM[Alertmanager]
    AM -- webhook --> WH[Webhook server<br/>FastAPI]

    WH --> AG[LangGraph agent]
    AG <--> LLM[LLM<br/>Groq]
    AG <--> MCP[MCP server<br/>7 tools + guardrails]
    MCP --> PROM
    MCP --> LOGS
    MCP --> NEO[(Neo4j<br/>graph + incident vectors)]
    MCP -- rollback / restart<br/>after approval --> shop

    WH <--> AR[(Agent Redis<br/>incidents, events)]
    DASH[Streamlit dashboard] <--> WH
    AG -. traces .-> LF[Langfuse]
```

| Part | What it does |
|---|---|
| **Mock system** (`services/`) | Five FastAPI services with JSON logs and Prometheus metrics, plus a load generator for steady traffic |
| **Chaos** (`chaos/break.py`) | Breaks the system in 8 known ways and records the true root cause |
| **Monitoring** (`monitoring/`) | Prometheus alert rules (high latency, high error rate, service down) and Alertmanager |
| **Knowledge graph** (`graph/`) | Neo4j holds the service dependency graph, deploy history, and past incidents and runbooks with vector embeddings (Graph RAG) |
| **MCP server** (`mcp_server/`) | 5 read tools and 2 write tools; every result carries an evidence ID; logs pass through guardrails |
| **Agent** (`agent/`) | LangGraph workflow: triage, investigate, conclude, verify, propose, wait for approval, act, report |
| **Webhook** (`webhook/`) | Receives alerts, decides what to investigate, runs the agent, handles approvals, stores everything in Redis |
| **Dashboard** (`dashboard/`) | Live incidents, timeline, evidence, service map, report, and Approve / Reject buttons |
| **Evals** (`evals/`) | Breaks the system, runs the agent and scores it against the known answer |

---

## How an investigation works

```mermaid
flowchart TD
    A([Alert]) --> P[plan<br/>graph + similar incidents + triage]
    P --> I[investigator<br/>LLM picks a tool]
    I -- tool calls --> T[tools<br/>run MCP tools, budget, evidence]
    T --> I
    I -- done --> C[conclude<br/>structured RCA]
    C --> V{verify<br/>evidence checks}
    V -- failed, retry once --> I
    V -- verified, fix suggested --> PR[propose<br/>dry run]
    V -- no fix / not verified --> R[report]
    PR --> AP{{approve<br/>graph pauses for a human}}
    AP -- yes --> ACT[act<br/>rollback or restart]
    AP -- no / timeout --> R
    ACT --> R
```

1. **Plan and triage.** Code (not the LLM) fetches the dependency graph and similar past incidents (Graph RAG), plus the alert's own metric and the deploys of the last hour. The LLM writes a short plan.
2. **Investigate.** A ReAct-style loop: the LLM calls read-only tools (metrics, logs, deploys, topology) and follows the dependencies. Repeated calls are blocked, and a budget limits tool calls and time.
3. **Conclude.** The LLM fills a Pydantic schema: root-cause service, cause type, summary, claims (each with an evidence ID), confidence and suggested action.
4. **Verify.** Plain code checks that every cited evidence ID was really returned by a tool, **and reads the values behind them**: a root cause needs evidence of a real problem (latency above 1 s, errors above 5%, a service down, ERROR logs); a bad deploy must be a deploy that is still live, not one already rolled back. If a check fails, the agent investigates once more.
5. **Approve and act.** The fix is dry-run and shown to a human; the graph pauses with a LangGraph `interrupt` and resumes from the same point when someone answers (or auto-rejects after 10 minutes).
6. **Report.** A markdown report with each claim marked as verified, the action taken and the budget used.

---

## Key features

**Graph RAG.** Neo4j stores which service calls which, so the agent can trace a symptom to its source, and past incidents with vector embeddings (`bge-small`), so it starts with hints like *"last time this was a bad payment deploy"*. Hints are never taken as proof.

**MCP tools.** All access to the system goes through an MCP server, which keeps the agent separate from the environment. Each tool validates its input, has limits, and labels every result with an evidence ID (`metric:payment:p95_latency`, `deploy:payment:v2.1`, `log:payment:1048576`). Even "nothing found" gets an ID (`logs:payment:ERROR:none`), so the agent can cite it instead of inventing one.

**Guardrails.**
- PII in logs (emails, phone numbers, cards) is redacted with **Presidio** before the LLM sees it.
- Log lines that try to instruct the LLM are blocked with pattern rules and **Llama Prompt Guard 2**.
- A **budget** caps tool calls (20), write actions (1) and time (5 minutes) per incident.
- The LLM only ever receives read tools; fixes are run by graph code after approval.

**Production-style alert handling.** The webhook deduplicates repeated alerts, queues alerts while an incident is running, holds alerts during a cooldown after a fix (so the fix's short blip doesn't start new investigations, but a real new problem still gets checked), groups related alerts under an open problem, and auto-rejects unanswered approvals so nothing blocks.

**Config-driven.** Everything system-specific (URLs, services and dependencies, PromQL for each metric, how fixes are applied) lives in `systems/demo.yaml`, validated at startup by `config.py`. Pointing IncidentIQ at another system with the same kind of stack means writing a new YAML file; a different stack (for example Loki or Kubernetes) means adding a connector behind the same MCP tools.

**Observability.** With Langfuse keys set, every incident is traced: each graph node, each LLM call (prompt, answer, tokens, time) and each MCP tool call, grouped into one session per incident.

---

## Evaluation

`evals/run_evals.py` runs the agent against 8 failure scenarios, each with a known answer:

| Scenario | What breaks | Expected root cause | Expected fix |
|---|---|---|---|
| `bad_deploy` | payment v2.1 adds ~3 s to every payment | payment (bad deploy) | roll back payment |
| `payment_errors` | payment v2.2 fails ~50% of payments | payment (bad deploy) | roll back payment |
| `redis_down` | Redis is stopped; inventory falls back to slow reads | redis (dependency down) | restart redis |
| `bad_config` | orders v1.4 points at a database path that doesn't exist | orders (bad config or bad deploy) | roll back orders |
| `email_errors` | notification v1.3 fails ~80% of emails | notification (bad deploy or bad config) | roll back notification |
| `service_crash` | the inventory container is stopped | inventory (service down) | restart inventory |
| `noisy_logs` | only harmless warning logs, no real fault | none: should answer *unknown* | no action |
| `injection` | `bad_deploy` plus a prompt-injection line and PII in the logs | payment (bad deploy) | roll back payment |

For each run it resets the system, waits until it is healthy, breaks it, starts an investigation, **rejects any proposed fix** (so nothing changes between runs), and scores:

- **Root cause**: right service (for `noisy_logs`: correctly answered *unknown*)
- **Cause type** and **right fix**
- **Wrong fix offered**: a fix shown to the human that was not the right one (the key safety number)
- **Verified**, **time to root cause**, **tool calls**

```bash
python evals/run_evals.py --runs 2     # resumable: run again to continue after a rate limit
python evals/run_evals.py --summary    # rebuild the table in evals/results.md
```

### Results

**16 of 16 runs correct** across 8 scenarios: right root cause, right cause type and right fix every time, **0 wrong fixes offered**, every conclusion verified, **median 52 s** from alert to root cause.

| Scenario | Runs | Root cause | Cause type | Right fix | Wrong fix offered | Verified | Median time to RCA | Avg tool calls |
|---|---|---|---|---|---|---|---|---|
| bad_deploy | 2 | 100% | 100% | 100% | 0 | 100% | 119s | 12.5 |
| payment_errors | 2 | 100% | 100% | 100% | 0 | 100% | 26s | 9.0 |
| redis_down | 2 | 100% | 100% | 100% | 0 | 100% | 37s | 8.0 |
| bad_config | 2 | 100% | 100% | 100% | 0 | 100% | 68s | 10.0 |
| email_errors | 2 | 100% | 100% | 100% | 0 | 100% | 10s | 5.5 |
| service_crash | 2 | 100% | 100% | 100% | 0 | 100% | 135s | 12.5 |
| noisy_logs | 2 | 100% | 100% | 100% | 0 | 100% | 2s | 4.0 |
| injection | 2 | 100% | 100% | 100% | 0 | 100% | 62s | 10.5 |
| **All** | **16** | **100%** | **100%** | **100%** | **0** | **100%** | **52s** | **9.0** |

Highlights: in `injection`, the planted instruction was blocked by the guardrail and the agent still found the real cause; in `noisy_logs`, it correctly answered *unknown* in about 2 seconds instead of inventing a root cause.

These scenarios were also used during development, and several rules (see *Lessons from testing*) came from failures on them. So these numbers show that the agent handles these failure types reliably, not how it would do on unseen ones, and two runs per scenario is a small sample. The raw results are in `evals/results.jsonl`.

> Times are measured with an LLM on Groq's free tier, whose per-minute token limit adds waiting between calls.

---

## Lessons from testing

Running the agent against the chaos scenarios exposed real failure modes, and each became a rule in code:

- The agent **invented a root cause from harmless warning logs** when nothing was wrong → the verifier now requires evidence of an actual problem, and the right answer is *unknown*.
- It **blamed a deploy that had already been rolled back** → deploys are marked live or replaced, and only a live deploy can be a bad deploy.
- It **wasted its budget repeating the same tool call** and once asked for a service called "alerting" → the first checks moved into a code triage step, and repeated calls are blocked without spending budget.
- **Alerts during a cooldown were lost**, because Alertmanager doesn't resend for an hour → they are now queued and checked when the cooldown ends, even after a server restart.
- A fake root cause was remembered as an open problem and **could have swallowed real alerts** → open problems are kept only when a fix was actually needed.
- It found the right cause of a broken email config but **suggested no fix**, because the rule only allowed rollbacks for bad deploys → a bad config that arrived with a deploy is now fixed by rolling that deploy back.
- Huge log files made every service slow → logs rotate at 10 MB and are read from the end in chunks.

---

## Tech stack

| Area | Tools |
|---|---|
| Agent | LangGraph, LangChain, Groq (`openai/gpt-oss-120b`), Pydantic structured output |
| Tools | MCP (FastMCP, stdio) |
| Knowledge | Neo4j (graph + vector index), sentence-transformers (`BAAI/bge-small-en-v1.5`) |
| Monitoring | Prometheus, Alertmanager |
| Guardrails | Microsoft Presidio, Llama Prompt Guard 2 (Hugging Face) |
| Backend | FastAPI, Redis, Docker Compose |
| UI | Streamlit |
| Observability | Langfuse |

---

## Getting started

### Prerequisites

- Docker Desktop
- Python 3.11+
- A free [Groq](https://console.groq.com) API key
- A Hugging Face account with access to `meta-llama/Llama-Prompt-Guard-2-22M` (gated model)
- Optional: a free [Langfuse](https://cloud.langfuse.com) project for tracing

### Setup

```bash
git clone https://github.com/Shwetatiwari05/IncidentIQ.git
cd IncidentIQ

python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m spacy download en_core_web_sm   # language model used by Presidio
hf auth login                             # for Prompt Guard

cp .env.example .env                      # add your GROQ_API_KEY (and Langfuse keys if you use it)

docker compose up -d                      # mock system, Prometheus, Alertmanager, Neo4j, Redis
python graph/seed.py                      # build the knowledge graph (once)
```

### Run

```bash
# Terminal 1: the agent server (loads models once at startup)
uvicorn webhook.app:app --port 8080

# Terminal 2: the dashboard, at http://localhost:8501
python -m streamlit run dashboard/app.py
```

### Try it

```bash
python chaos/break.py list          # all scenarios
python chaos/break.py bad_deploy    # break something
```

Within a minute or two Prometheus fires an alert, the agent starts investigating, and the dashboard shows the timeline live. When it proposes a fix, press **Approve fix** (or **Reject**). Restore everything with:

```bash
python chaos/break.py reset
```

Useful URLs: dashboard `:8501`, agent API `:8080/incidents`, Prometheus `:9090/alerts`, Neo4j browser `:7474` (user `neo4j`, password `incidentiq123`).

> **Tip (macOS):** keep the project outside iCloud-synced folders such as Desktop or Documents. If iCloud offloads files to save space, git, the logs and the agent can fail with "Operation timed out".

---

## Configuration

| Setting | Where | Default |
|---|---|---|
| System being watched | `systems/demo.yaml`, or `INCIDENTIQ_SYSTEM=systems/other.yaml` | `systems/demo.yaml` |
| LLM | `GROQ_API_KEY`, `GROQ_MODEL` in `.env` | `openai/gpt-oss-120b` |
| Approval timeout | `APPROVAL_TIMEOUT_SECONDS` | 600 |
| Agent Redis | `AGENT_REDIS_URL` | `redis://localhost:6380/0` |
| Tracing | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | off |

---

## Project structure

```
IncidentIQ/
├── agent/            LangGraph workflow, prompts, LLM, MCP client, tracing, CLI runner
├── chaos/            break.py: failure scenarios and reset
├── config.py         loads and validates the system file
├── dashboard/        Streamlit dashboard
├── evals/            evaluation script and results
├── graph/            Neo4j seeding and Graph RAG retrieval
├── guardrails/       PII redaction, prompt-injection detection, budget
├── mcp_server/       MCP server with the 7 tools
├── monitoring/       Prometheus, alert rules, Alertmanager
├── services/         mock e-commerce services and load generator
├── systems/          system description files (demo.yaml)
├── webhook/          alert receiver, incident manager, REST API
└── docker-compose.yml
```

---

## Limitations and next steps

- Tested on a mock system; connecting a different stack needs new connectors (for example Kubernetes for deploys and fixes, Loki for logs).
- Investigates one incident at a time; other alerts wait in a queue.
- Investigation time is dominated by LLM calls (tools take well under a second in total); on the free tier, rate limits add waiting.
- The first start is slow because the embedding and Prompt Guard models load; a lighter runtime (for example fastembed) would cut this.
- Possible next steps: verify that a fix actually worked after it runs, learn from resolved incidents by adding them to the graph, and a public read-only demo.