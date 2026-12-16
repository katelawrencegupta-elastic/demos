#!/usr/bin/env python3
"""Walkthrough section 5 as a script: ask the LLM Ops Analyst a question, then audit the trace of that very run.

  python3 06_audit_agent.py                     # ask the demo question, then print the audit tables
  python3 06_audit_agent.py "your question"     # ask something else
  python3 06_audit_agent.py --conversation ID   # skip the question, audit an existing conversation

Needs 04_agent_builder.py to have run, and an Elastic 9.5+ project (Agent Builder runs are traced automatically).
"""
import argparse
import time

from common import esql, kb

AGENT_ID = "llm-ops-analyst"
QUESTION = ("Are any of our guardrails letting violations through, and how is our Anthropic spend "
            "tracking against budget this month?")

ap = argparse.ArgumentParser()
ap.add_argument("question", nargs="?", default=QUESTION)
ap.add_argument("--conversation", help="audit this Agent Builder conversation id (the UUID) instead of asking a new question")
ap.add_argument("--wait", type=int, default=90, help="seconds to wait for the run's spans to be searchable")
args = ap.parse_args()

PER_RUN = """FROM traces-agent_builder.otel-*
| WHERE @timestamp >= NOW() - 24 hours AND attributes.gen_ai.conversation.id IS NOT NULL
| EVAL is_llm = CASE(attributes.gen_ai.operation.name == "chat", 1, 0),
       is_tool = CASE(attributes.gen_ai.operation.name == "execute_tool", 1, 0),
       failed = CASE(status.code == "Error", 1, 0)
| STATS spans = COUNT(*), model_calls = SUM(is_llm), tool_calls = SUM(is_tool), failed_spans = SUM(failed),
        input_tokens = SUM(attributes.gen_ai.usage.input_tokens), output_tokens = SUM(attributes.gen_ai.usage.output_tokens),
        started = MIN(@timestamp) BY conversation = attributes.gen_ai.conversation.id
| SORT started DESC
| LIMIT 20"""

REPLAY = """FROM traces-agent_builder.otel-*
| WHERE attributes.gen_ai.conversation.id == "{cid}"
| EVAL duration_ms = ROUND(duration / 1000000.0)
| KEEP @timestamp, name, duration_ms, attributes.gen_ai.tool.name, attributes.gen_ai.request.model, attributes.gen_ai.usage.input_tokens, status.code
| SORT @timestamp ASC"""

TOOL_FAILURES = """FROM traces-agent_builder.otel-*
| WHERE attributes.gen_ai.operation.name == "execute_tool"
| STATS calls = COUNT(*), failures = COUNT(CASE(status.code == "Error", 1, null)), avg_ms = ROUND(AVG(duration) / 1000000.0)
    BY tool = attributes.gen_ai.tool.name
| SORT calls DESC"""


def table(title, rows, cap=30):
    print(f"\n=== {title} ===")
    if not rows:
        print("(no rows)")
        return
    cols = list(rows[0])
    short = {c: c.replace("attributes.gen_ai.", "") for c in cols}
    cells = [[("" if r[c] is None else str(r[c])) for c in cols] for r in rows[:cap]]
    widths = [max(len(short[c]), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    widths = [min(w, 44) for w in widths]
    fmt = lambda vals: "  ".join(v[:w].ljust(w) for v, w in zip(vals, widths))
    print(fmt([short[c] for c in cols]))
    print(fmt(["-" * w for w in widths]))
    for row in cells:
        print(fmt(row))
    if len(rows) > cap:
        print(f"... {len(rows) - cap} more rows")


cid = args.conversation
if not cid:
    print(f"Asking {AGENT_ID}: {args.question}\n(real LLM call, usually 20-60 seconds)")
    t0 = time.time()
    r = kb("POST", "/api/agent_builder/converse", {"input": args.question, "agent_id": AGENT_ID})
    cid = r["conversation_id"]
    tools = [s.get("tool_id") for s in r.get("steps", []) if s.get("type") == "tool_call"]
    print(f"\nAnswered in {time.time() - t0:.0f}s. Tools the agent called: {', '.join(tools) or 'none'}")
    print("\n--- answer ---\n" + r["response"]["message"] + "\n--------------")
print(f"Agent Builder conversation id: {cid}")

# The API's conversation id is not the id on the spans: link them through the round's trace_id.
convo = kb("GET", f"/api/agent_builder/conversations/{cid}")
trace_id = (convo.get("rounds") or [{}])[-1].get("trace_id")
if not trace_id:
    raise SystemExit("The conversation has no trace_id: tracing is not available on this project (needs Elastic 9.5+).")
print(f"Trace id: {trace_id}")

# Spans are exported asynchronously: wait until this run shows up in the trace data.
deadline = time.time() + args.wait
rows = []
while time.time() < deadline:
    rows = esql(f'FROM traces-agent_builder.otel-* | WHERE trace_id == "{trace_id}" '
                '| STATS otel_conversation = MAX(attributes.gen_ai.conversation.id)')
    if rows and rows[0]["otel_conversation"]:
        break
    rows = []
    print("  waiting for spans...")
    time.sleep(10)
if not rows:
    print(f"No spans for trace {trace_id} after {args.wait}s. Re-run with --conversation {cid} to audit it later.")
    otel_cid = None
else:
    otel_cid = rows[0]["otel_conversation"]
    print(f"Conversation id on the spans (the one the audit table shows): {otel_cid}")

table("Recent agent runs (newest first; your run is the row with that conversation id)", esql(PER_RUN))
table(f"Replay of your run ({otel_cid})", esql(REPLAY.format(cid=otel_cid)) if otel_cid else [])
table("Which tools fail, and how often (all runs, all time)", esql(TOOL_FAILURES))
