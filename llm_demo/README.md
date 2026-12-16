# LLM Observability demo: "Aurora Outfitters"

One story, five questions a platform / compliance team asks about LLM usage. Runs on an Elastic Serverless project (9.7).

| # | Question | Where it lives | Data |
|---|---|---|---|
| 1 | Is our LLM platform healthy and what is it costing us? | Prebuilt integration dashboards (Bedrock, OpenAI, Anthropic) | synthetic, in the real integration data streams |
| 2 | Why was this one request slow / expensive / failing? | Traces: `traces-generic.otel-*` | **real**: `app/support_assistant.py` calls Claude and exports OpenTelemetry |
| 3 | How did the agent reach that answer? | Agent Builder auto-tracing: `traces-agent_builder.otel-*`, `logs-agent_builder.otel-*` | **real**: the `LLM Ops Analyst` agent |
| 4 | Will we be throttled or blow the budget? | Alert rules (OpenAI 80% TPM, Anthropic 80% of budget) | real rules on the data |
| 5 | Did the guardrails block it? | Bedrock Guardrails dashboard + guardrail rules | synthetic, parsed by the integration's real ingest pipeline |

## Setup (about 2 minutes)
```bash
# .env needs ELASTIC_URL and ELASTIC_API_KEY (Kibana + OTLP URLs are derived from ELASTIC_URL)
python3 01_install_integrations.py      # aws_bedrock, openai, anthropic_metrics: dashboards, mappings, pipelines, rule templates
python3 02_generate_data.py --delete-first   # 6 days of data ending now (re-run before each demo so "now" is fresh)
python3 03_rules.py                     # 4 alert rules, 1-minute schedule
python3 04_agent_builder.py             # LLM Ops Analyst agent + 4 ES|QL tools
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python app/support_assistant.py --n 40      # live traces (about 2 min; real Claude calls via the Elastic-managed connector)
```
Re-run `02_generate_data.py --delete-first` shortly before presenting: the OpenAI rule only looks at the last 15 minutes, and the
backfill ends at "now".

## Demo script (about 20 min)
**1. Overview (3 min)**. Kibana > Dashboards: *[Amazon Bedrock] Overview*, *[Metrics OpenAI] OpenAI Usage Overview*, *[Anthropic] Usage & Rate Limit Monitor*.
"No code changes: these come from the integrations." Tokens, latency and invocations by model, from the same requests across dashboards.

**2. Cost and rate limits (3 min)**. *[Anthropic] Cost & Billing*: spend by workspace/model, about $445 month-to-date against a $1,000 budget.
Then fire the incidents live:
```bash
python3 05_trigger.py openai-spike      # marketing gpt-4o -> ~92% of its TPM limit
python3 05_trigger.py anthropic-cost    # +$400 runaway Opus job in staging -> over 80% of budget
```
Kibana > Alerts: both fire within 1-2 minutes. The OpenAI alert clears itself 15 minutes later; re-run `02_generate_data.py --delete-first` to reset spend.

**3. One bad request (5 min)**. Observability > Applications / Discover on `traces-generic.otel-*`, service `aurora-support-assistant`.
Show a trace: `handle_support_request` > `execute_tool lookup_order` (timeout) and `chat claude-sonnet-4-5` (about 5k input tokens, slow). Attributes: model, tokens, finish reason, prompt/response.
ES|QL: [queries/tracing.esql](queries/tracing.esql).

**4. Agent audit (5 min)**. Agent Builder > *LLM Ops Analyst*. Ask: *"Are any of our guardrails letting violations through, and how is our Anthropic spend tracking against budget?"*
Then audit that very run: [queries/agent_builder_audit.esql](queries/agent_builder_audit.esql). Every agent run is auto-traced: spans, model calls, tool calls, failures, tokens.
Or do both in one command: `python3 06_audit_agent.py` asks the question, then prints the run table and a step-by-step replay of that run (it links the run to its spans through the conversation's `trace_id`).

**5. Guardrails (3 min)**. *[Amazon Bedrock] Guardrails* dashboard, then ask the agent about `gr-hr-pilot`.
Story: `gr-support-prod` enforces (BLOCKED / ANONYMIZED); `gr-hr-pilot` is detect-only (`NONE`), so it sees SSNs/cards and lets them through. The rule *Guardrail detected a violation but did not block it* is active.
```bash
python3 05_trigger.py injection         # 16 blocked prompt-injection attempts -> surge rule fires
```

## Files
| | |
|---|---|
| `scenario.py` | the fictional company, models, limits and budget (shared by generator and trigger) |
| `02_generate_data.py` | synthetic backfill; Bedrock metrics are derived from the same simulated requests as the logs. Also fills the *[Amazon Bedrock] Overview* panels for error rate by type, throttles by model, generated images (Nova Canvas / Titan Image metrics) and initial vs final response time (streaming invocation logs) |
| `06_audit_agent.py` | section 4 as a script: asks the agent the demo question, then prints the audit table and a replay of that run |
| `app/support_assistant.py` | instrumented app. `--backend connector` (default, real Claude, no key), `anthropic` (needs `ANTHROPIC_API_KEY`), `mock` |
| `queries/*.esql` | the ES|QL shown on screen (all verified to run) |

## Notes and caveats
- **Synthetic vs real.** Bedrock/OpenAI/Anthropic data is generated, because the integrations need real cloud accounts. It goes through the genuine ingest pipelines
  (raw Bedrock invocation logs and raw OpenAI usage rows), so field names, dashboards and packaged alert rules behave like a real customer's. Say so if asked.
- **Backfill limit.** Bedrock metrics are time-series streams that accept at most 7 days back, so the backfill is 6 days. The Anthropic month-to-date figure therefore covers only those days.
- **Anthropic cost alert.** The packaged rule treats `anthropic.cost.amount` as cents, which is how the generator writes it.
- **Shared project.** `traces-agent_builder.otel-*` also contains runs from other demos in this project; the audit queries cover all of them, not just this agent.
- Dashboards were checked by querying the underlying data, not by eyeballing every panel: open each once before presenting.
