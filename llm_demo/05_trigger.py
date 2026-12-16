#!/usr/bin/env python3
"""Fire a demo incident on cue (writes fresh documents stamped 'now'). The rules run every minute,
so the alert appears in Kibana within ~1-2 minutes.

  python3 05_trigger.py openai-spike       marketing gpt-4o jumps to ~92% of its TPM limit  -> rate-limit alert
  python3 05_trigger.py anthropic-cost     runaway Opus job in staging pushes MTD spend over 80% of budget -> budget alert
  python3 05_trigger.py injection          burst of prompt-injection attempts against the support assistant -> surge alert
"""
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone

from common import bulk
from scenario import *

what = sys.argv[1] if len(sys.argv) > 1 else ""
spec = importlib.util.spec_from_file_location("gen", "02_generate_data.py")
saved, sys.argv = sys.argv, [sys.argv[0]]
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)
sys.argv = saved
now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
gen.NOW = now

if what == "openai-spike":
    project, model, snap = "proj_aurora_marketing", "gpt-4o", "gpt-4o-2024-08-06"
    tpm = OPENAI_LIMITS[(project, model, snap)]
    docs = [gen.openai_limit_doc(now, project, model, tpm)]
    for m in range(3):
        t = now - timedelta(minutes=m)
        tot = int(tpm * (0.92 - 0.03 * m))
        docs.append(gen.openai_completion_doc(t, timedelta(minutes=1), project, snap, int(tot * .8), int(tot * .2), tot // 900))
    print(f"openai-spike: {docs[1][1]['message'][:0]}marketing gpt-4o at ~92% of {tpm:,} TPM")
elif what == "anthropic-cost":
    ws, model = "wrkspc_aurora_support_staging", "claude-opus-4-5-20251101"
    day = now.replace(hour=0, minute=0)
    docs = [("metrics-anthropic_metrics.cost-default", {
        "@timestamp": gen.iso(now), "data_stream": {"type": "metrics", "dataset": "anthropic_metrics.cost", "namespace": "default"},
        "event": {"dataset": "anthropic_metrics.cost"},
        "anthropic": {"cost": {"amount": 40000.0, "currency": "USD", "bucket_start_time": gen.iso(day),
                               "bucket_end_time": gen.iso(day + timedelta(days=1)), "workspace_id": ws,
                               "description": "Claude Opus 4.5 Usage"}}, "tags": ["forwarded"]})]
    print("anthropic-cost: +$400 Opus spend in the staging workspace")
elif what == "injection":
    docs = []
    for i in range(16):
        r = gen.make_request(now - timedelta(seconds=i * 20), force="attack")
        r.update(caller="aurora-support-assistant", gid="gr-support-prod", action="BLOCKED", intervened=True,
                 answer=gen.BLOCK_MSG, out_tok=12)
        docs.append(gen.bedrock_log_doc(r))
    print("injection: 16 blocked prompt-injection attempts in the last 5 minutes")
else:
    raise SystemExit(__doc__)

ok, bad = bulk(docs)
print(f"indexed {ok}, failed {bad}")
