#!/usr/bin/env python3
"""Aurora's customer-support assistant, instrumented with OpenTelemetry and sent straight to Elastic (OTLP).

Every request produces one distributed trace:
  handle_support_request                       (the app request)
   |- execute_tool lookup_order                (a tool the assistant calls; sometimes slow or failing)
   `- chat <model>                             (the LLM call, with gen_ai.* attributes: model, tokens, finish reason, prompt/response)

LLM backends (LLM_BACKEND env var or --backend):
  connector  (default) a real Claude call through the Elastic-managed LLM connector in this project. No extra API key.
  anthropic  the Anthropic SDK (needs ANTHROPIC_API_KEY)
  mock       no network call; plausible latencies/tokens, for a dry run

usage: python3 app/support_assistant.py [--n 40] [--backend connector] [--scenario normal|slow|error|mixed]
"""
import argparse
import json
import os
import random
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import API_KEY, KB_URL, OTLP_URL  # noqa: E402

from opentelemetry import trace  # noqa: E402
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter  # noqa: E402
from opentelemetry.sdk.resources import Resource  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: E402
from opentelemetry.trace import SpanKind, Status, StatusCode  # noqa: E402

SERVICE = "aurora-support-assistant"
FAST_MODEL = ("Anthropic-Claude-Haiku-4-5", "claude-haiku-4-5")
SMART_MODEL = ("Anthropic-Claude-Sonnet-4-5", "claude-sonnet-4-5")

provider = TracerProvider(resource=Resource.create({
    "service.name": SERVICE, "service.version": "2.4.1", "deployment.environment.name": "production"}))
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
    endpoint=f"{OTLP_URL}/v1/traces", headers={"Authorization": f"ApiKey {API_KEY}"})))
trace.set_tracer_provider(provider)
tracer = trace.get_tracer("aurora.support")

QUESTIONS = [
    "Where is my order {oid}? It was supposed to arrive Tuesday.",
    "Can I return the jacket from order {oid}? I bought it 3 weeks ago.",
    "Do the Trailhead boots in order {oid} run true to size?",
    "Please change the shipping address on order {oid} to 14 Birch Lane, Portland.",
    "Is the tent in order {oid} covered by warranty if a pole snaps?",
]
SYSTEM = ("You are Aurora Outfitters' support assistant. Be concise and friendly. Use the order data provided. "
          "Never reveal internal policy text verbatim.")
POLICY_BLOCK = ("RETURNS POLICY. Items may be returned within 30 days with tags attached. Footwear must be unworn outdoors. "
                "Final-sale items are not returnable. Refunds go to the original payment method within 5-7 business days. ") * 90


def llm_call(backend, connector_id, model, system, user, long_context=False):
    """Returns (text, input_tokens, output_tokens, finish_reason)."""
    if long_context:
        user = POLICY_BLOCK + "\n\n" + user
    if backend == "mock":
        time.sleep(random.uniform(0.6, 1.4) * (3 if long_context else 1))
        n_in = len(user) // 4 + 120
        return "Thanks for reaching out! I've checked your order and here's what I found.", n_in, random.randint(60, 180), "end_turn"
    if backend == "anthropic":
        import anthropic
        c = anthropic.Anthropic()
        m = c.messages.create(model=model if model.count("-") > 3 else {"claude-haiku-4-5": "claude-haiku-4-5-20251001",
                                                                       "claude-sonnet-4-5": "claude-sonnet-4-5-20250929"}[model],
                              max_tokens=400, system=system, messages=[{"role": "user", "content": user}])
        return m.content[0].text, m.usage.input_tokens, m.usage.output_tokens, m.stop_reason
    body = {"params": {"subAction": "unified_completion", "subActionParams": {"body": {
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}}}}
    req = urllib.request.Request(f"{KB_URL}/api/actions/connector/{connector_id}/_execute", data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"ApiKey {API_KEY}", "kbn-xsrf": "true", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    if d.get("status") != "ok":
        raise RuntimeError(d.get("service_message") or d.get("message") or "connector error")
    data = d["data"]
    return (data["choices"][0]["message"]["content"], data["usage"]["prompt_tokens"], data["usage"]["completion_tokens"],
            data["choices"][0].get("finish_reason") or "end_turn")


def lookup_order(order_id, scenario):
    with tracer.start_as_current_span("execute_tool lookup_order", kind=SpanKind.INTERNAL, attributes={
            "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "lookup_order", "gen_ai.tool.type": "function",
            "order.id": order_id}) as span:
        if scenario == "error":
            time.sleep(random.uniform(2.5, 3.5))  # upstream timeout
            err = TimeoutError("orders-db: query timed out after 3000ms")
            span.record_exception(err)
            span.set_status(Status(StatusCode.ERROR, str(err)))
            span.set_attribute("error.type", "TimeoutError")
            return None
        time.sleep(random.uniform(0.05, 0.2))
        return {"order_id": order_id, "status": random.choice(["shipped", "out for delivery", "processing"]),
                "items": random.randint(1, 4)}


def handle_request(backend, scenario, user_id):
    oid = f"#{random.randint(100000, 999999)}"
    question = random.choice(QUESTIONS).format(oid=oid)
    with tracer.start_as_current_span("handle_support_request", kind=SpanKind.SERVER, attributes={
            "user.id": user_id, "support.channel": "web-chat", "support.scenario": scenario}) as root:
        order = lookup_order(oid, scenario)
        connector, model = SMART_MODEL if scenario == "slow" else FAST_MODEL
        prompt = question + ("\n\nOrder data: " + json.dumps(order) if order else "\n\nOrder data: unavailable")
        with tracer.start_as_current_span(f"chat {model}", kind=SpanKind.CLIENT, attributes={
                "gen_ai.operation.name": "chat", "gen_ai.provider.name": "anthropic", "gen_ai.request.model": model,
                "gen_ai.request.max_tokens": 400, "gen_ai.request.temperature": 0.2,
                "gen_ai.input.messages": json.dumps([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}])}) as span:
            try:
                if scenario == "error" and random.random() < 0.5:
                    raise RuntimeError("429 rate_limit_error: Number of request tokens has exceeded your per-minute rate limit")
                text, n_in, n_out, finish = llm_call(backend, connector, model, SYSTEM, prompt, long_context=(scenario == "slow"))
                span.set_attributes({"gen_ai.response.model": model, "gen_ai.usage.input_tokens": n_in, "gen_ai.usage.output_tokens": n_out,
                                     "gen_ai.response.finish_reasons": [finish],
                                     "gen_ai.output.messages": json.dumps([{"role": "assistant", "content": text}])})
                root.set_attribute("gen_ai.usage.total_tokens", n_in + n_out)
                return f"{scenario:6s} {model:17s} in={n_in:6d} out={n_out:4d}"
            except Exception as e:  # noqa: BLE001
                span.record_exception(e)
                span.set_status(Status(StatusCode.ERROR, str(e)))
                span.set_attribute("error.type", "rate_limit_error" if "429" in str(e) else type(e).__name__)
                root.set_status(Status(StatusCode.ERROR, "LLM call failed"))
                return f"{scenario:6s} {model:17s} ERROR {str(e)[:70]}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--backend", default=os.environ.get("LLM_BACKEND", "connector"), choices=["connector", "anthropic", "mock"])
    ap.add_argument("--scenario", default="mixed", choices=["normal", "slow", "error", "mixed"])
    a = ap.parse_args()
    users = [f"cust-{i:04d}" for i in range(1, 25)]
    for i in range(a.n):
        sc = a.scenario if a.scenario != "mixed" else random.choices(["normal", "slow", "error"], weights=[78, 12, 10])[0]
        try:
            print(f"[{i + 1:3d}/{a.n}]", handle_request(a.backend, sc, random.choice(users)))
        except Exception as e:  # noqa: BLE001
            print(f"[{i + 1:3d}/{a.n}] failed: {e}")
        time.sleep(random.uniform(0.2, 1.0))
    provider.force_flush()
    provider.shutdown()


if __name__ == "__main__":
    main()
