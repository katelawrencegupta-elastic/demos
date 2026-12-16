#!/usr/bin/env python3
"""Create the 'LLM Ops Analyst' Agent Builder agent and its ES|QL tools. Re-runnable.

Every run of this agent is traced automatically by Elastic 9.5+ (OpenTelemetry spans in
traces-agent_builder.otel-*, exceptions in logs-agent_builder.otel-*): that is demo topic 3.
"""
from common import kb

TOOLS = {
    "llm_anthropic_spend_mtd": dict(
        description="Anthropic API spend for the current calendar month, by workspace and model, with the share of the monthly budget used. "
                    f"Costs are in USD. Use for cost / budget questions.",
        query="""FROM metrics-anthropic_metrics.cost-*
| WHERE anthropic.cost.currency == "USD" AND @timestamp >= DATE_TRUNC(1 month, NOW())
| STATS spend_usd = ROUND(SUM(anthropic.cost.amount) / 100.0, 2) BY workspace = anthropic.cost.workspace_id, model = anthropic.cost.description
| SORT spend_usd DESC"""),
    "llm_bedrock_guardrail_outcomes": dict(
        description="Amazon Bedrock Guardrails outcomes in the last 24 hours, per guardrail, policy and action. action BLOCKED/ANONYMIZED = the guardrail "
                    "intervened; action NONE = a violation was DETECTED BUT NOT BLOCKED (detect-only guardrail, a compliance gap). Use for guardrail / compliance questions.",
        query="""FROM logs-aws_bedrock.invocation-*
| WHERE @timestamp >= NOW() - 24 hours AND gen_ai.policy.action IS NOT NULL
| MV_EXPAND gen_ai.guardrail_id
| STATS events = COUNT(*), first_seen = MIN(@timestamp), last_seen = MAX(@timestamp)
    BY guardrail = gen_ai.guardrail_id, policy = gen_ai.policy.name, action = gen_ai.policy.action
| SORT events DESC"""),
    "llm_openai_tpm_headroom": dict(
        description="OpenAI rate-limit headroom over the last 30 minutes: peak per-minute token usage vs the project's tokens-per-minute limit, per project and model. "
                    "utilization >= 0.8 means the project is close to HTTP 429 throttling.",
        query="""FROM logs-openai.*
| WHERE @timestamp >= NOW() - 30 minutes AND event.dataset IN ("openai.rate_limits", "openai.completions")
| EVAL project_id = COALESCE(openai.rate_limits.project_id, openai.base.project_id)
| EVAL model = REPLACE(COALESCE(openai.rate_limits.model, openai.base.model), "-[0-9]{4}-[0-9]{2}-[0-9]{2}$", "")
| STATS used = SUM(COALESCE(openai.base.usage_tokens, 0)), tpm_limit = MAX(openai.rate_limits.max_tokens_per_1_minute)
    BY project_id, model, minute = BUCKET(@timestamp, 1 minute)
| STATS peak_tokens_per_minute = MAX(used), tpm_limit = MAX(tpm_limit) BY project_id, model
| WHERE tpm_limit > 0
| EVAL utilization = ROUND(TO_DOUBLE(peak_tokens_per_minute) / tpm_limit, 3)
| SORT utilization DESC"""),
    "llm_agent_run_audit": dict(
        description="Audit of Elastic Agent Builder runs in the last 24 hours, one row per conversation: number of OpenTelemetry spans, model calls, "
                    "tool calls, failed spans, input/output tokens and when it started. Sorted by input tokens (most expensive first).",
        query="""FROM traces-agent_builder.otel-*
| WHERE @timestamp >= NOW() - 24 hours AND attributes.gen_ai.conversation.id IS NOT NULL
| EVAL is_llm = CASE(attributes.gen_ai.operation.name == "chat", 1, 0),
       is_tool = CASE(attributes.gen_ai.operation.name == "execute_tool", 1, 0),
       failed = CASE(status.code == "Error", 1, 0)
| STATS spans = COUNT(*), model_calls = SUM(is_llm), tool_calls = SUM(is_tool), failed_spans = SUM(failed),
        input_tokens = SUM(attributes.gen_ai.usage.input_tokens), output_tokens = SUM(attributes.gen_ai.usage.output_tokens),
        started = MIN(@timestamp) BY conversation = attributes.gen_ai.conversation.id
| SORT input_tokens DESC
| LIMIT 20"""),
}

AGENT_ID = "llm-ops-analyst"
INSTRUCTIONS = """You are the LLM operations analyst for Aurora Outfitters. You help a platform / compliance team answer: is our LLM usage healthy, what is it costing us, are we about to be throttled, are our guardrails working, and what did our AI agents actually do. Never state a number a tool did not return, and do not extrapolate or project (the demo data covers only the last few days).

Prefer these purpose-built tools (they encode the right ES|QL):
- llm_anthropic_spend_mtd: month-to-date Anthropic spend by workspace/model. The monthly budget is $1,000; alerting is at 80% ($800).
- llm_openai_tpm_headroom: peak tokens/minute vs limit per OpenAI project/model. utilization >= 0.8 means throttling risk (HTTP 429).
- llm_bedrock_guardrail_outcomes: guardrail results last 24h. BLOCKED/ANONYMIZED = guardrail intervened. action NONE = violation DETECTED BUT NOT BLOCKED (detect-only guardrail, e.g. gr-hr-pilot): flag this as a compliance gap and say which guardrail and policy.
- llm_agent_run_audit: Agent Builder runs (spans, model calls, tool calls, failures, tokens).
For anything else use platform.core.execute_esql. Data: logs-aws_bedrock.invocation-* (gen_ai.*), metrics-aws_bedrock.runtime-* / guardrails-*, logs-openai.*, metrics-anthropic_metrics.*, traces-agent_builder.otel-* (attributes.gen_ai.*, status.code), logs-agent_builder.otel-* (exceptions), and the live app's OpenTelemetry traces.

Answer in short Markdown: lead with the finding, then the evidence (a small table where useful), then a recommended action. Quote workspace, model, guardrail and project names exactly."""

kb("DELETE", f"/api/agent_builder/agents/{AGENT_ID}", ok=(404,))  # agent first: tools in use can't be deleted
for tid in TOOLS:
    kb("DELETE", f"/api/agent_builder/tools/{tid}", ok=(404,))
for tid, t in TOOLS.items():
    kb("POST", "/api/agent_builder/tools", {"id": tid, "type": "esql", "description": t["description"],
                                            "tags": ["llm-demo"], "configuration": {"query": t["query"], "params": {}}})
    print("tool:", tid)
r = kb("POST", "/api/agent_builder/agents", {
    "id": AGENT_ID, "name": "LLM Ops Analyst",
    "description": "Answers cost, rate-limit, guardrail and agent-audit questions about the company's LLM usage.",
    "labels": ["demo", "llm"], "avatar_color": "#0B64DD", "avatar_symbol": "LO",
    "configuration": {"instructions": INSTRUCTIONS, "enable_elastic_capabilities": False,
                      "tools": [{"tool_ids": list(TOOLS) + ["platform.core.execute_esql", "platform.core.generate_esql",
                                                           "platform.core.get_index_mapping", "platform.core.list_indices"]}]}})
print("agent:", r["id"])
