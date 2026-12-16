#!/usr/bin/env python3
"""Create the demo's alert rules (idempotent: re-running replaces rules of the same name).

  1. [OpenAI] Rate limit headroom low        packaged template; fires at >= 80% of the TPM limit
  2. [Anthropic] Monthly budget >= 80%       packaged template, threshold lowered to 80% of the demo budget
  3. [Bedrock] Guardrail detected, not blocked   custom: detect-only guardrail saw a violation and let it through
  4. [Bedrock] Prompt-injection surge        custom: many prompt attacks blocked in 15 minutes
"""
import json
from common import kb
from scenario import MONTHLY_BUDGET_CENTS, BUDGET_ALERT_FRACTION

ALERT_CONSUMER = "stackAlerts"


def template(pkg, version, name):
    return kb("GET", f"/api/fleet/epm/packages/{pkg}/{version}/kibana/alerting_rule_template/{name}.json")["attributes"]


def pkg_version(pkg):
    return kb("GET", f"/api/fleet/epm/packages/{pkg}")["item"]["version"]


def clear_demo_rules():
    for r in kb("GET", "/api/alerting/rules/_find?per_page=100").get("data", []):
        if {"demo", "llm"} <= set(r.get("tags", [])):
            kb("DELETE", f"/api/alerting/rule/{r['id']}")
            print(f"removed previous: {r['name']}")


def upsert(name, rule_type, schedule, params, tags, alert_delay=1):
    params = {"size": 0, "threshold": [0], "thresholdComparator": ">", "timeField": "@timestamp", **params}
    body = {"name": name, "rule_type_id": rule_type, "consumer": ALERT_CONSUMER, "enabled": True,
            "schedule": {"interval": schedule}, "params": params, "tags": tags, "actions": [],
            "alert_delay": {"active": alert_delay}}
    r = kb("POST", "/api/alerting/rule", body)
    print(f"created: {name}  ({r['id']})")


def es_query_params(esql, window_size, window_unit):
    return {"searchType": "esqlQuery", "esqlQuery": {"esql": esql}, "size": 0, "threshold": [0], "thresholdComparator": ">",
            "timeField": "@timestamp", "timeWindowSize": window_size, "timeWindowUnit": window_unit, "groupBy": "row"}


clear_demo_rules()

# 1. OpenAI rate-limit headroom (packaged)
t = template("openai", pkg_version("openai"), "openai-rate-limit-headroom-low")
upsert("[OpenAI] Rate limit headroom low (>=80% of TPM)", t["ruleTypeId"], "1m", t["params"], ["demo", "llm", "openai", "rate-limit"])

# 2. Anthropic monthly budget (packaged, threshold = 80% of demo budget)
t = template("anthropic_metrics", pkg_version("anthropic_metrics"), "anthropic_metrics-monthly-budget-spend")
threshold = int(MONTHLY_BUDGET_CENTS * BUDGET_ALERT_FRACTION)
p = json.loads(json.dumps(t["params"]))
p["esqlQuery"]["esql"] = p["esqlQuery"]["esql"].replace("monthly_cost_cents > 100000", f"monthly_cost_cents > {threshold}")
assert str(threshold) in p["esqlQuery"]["esql"], "budget threshold replace failed"
upsert(f"[Anthropic] Monthly spend >= {int(BUDGET_ALERT_FRACTION*100)}% of ${MONTHLY_BUDGET_CENTS//100:,} budget", t["ruleTypeId"], "1m",
       p, ["demo", "llm", "anthropic", "cost"])

# 3. Guardrail detected a violation but did not block it
upsert("[Bedrock] Guardrail detected a violation but did not block it", ".es-query", "1m", es_query_params(
    """FROM logs-aws_bedrock.invocation-*
| WHERE gen_ai.policy.action == "NONE"
| MV_EXPAND gen_ai.guardrail_id
| STATS violations_let_through = COUNT(*) BY gen_ai.guardrail_id
| WHERE violations_let_through > 0""", 60, "m"), ["demo", "llm", "bedrock", "guardrails", "compliance"])

# 4. Prompt-injection surge
upsert("[Bedrock] Prompt-injection surge (blocked attacks)", ".es-query", "1m", es_query_params(
    """FROM logs-aws_bedrock.invocation-*
| WHERE gen_ai.policy.name == "content_policy" AND gen_ai.policy.action == "BLOCKED"
| STATS blocked = COUNT(*)
| WHERE blocked >= 10""", 15, "m"), ["demo", "llm", "bedrock", "guardrails", "security"])
