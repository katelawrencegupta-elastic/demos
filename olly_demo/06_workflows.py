"""Register the alert -> case -> RCA agent -> case updates workflow, attach it to the demo alert rules (idempotent)."""
import pathlib, sys
from common import kb

H = pathlib.Path(__file__).parent
YAML = (H / "workflows" / "alert_to_rca_case.yaml").read_text()
ex = lambda t, p=None: kb("POST", "/api/agent_builder/tools/_execute", {"tool_id": t, "tool_params": p or {}})["results"][0]["data"]

v = ex("platform.workflows.validate_workflow", {"yaml": YAML})["result"]
errs = [d["message"] for d in v["diagnostics"] if d["severity"] == "error"]
if errs:
    raise SystemExit(f"invalid workflow: {errs}")
existing = {w["name"]: w["id"] for w in kb("GET", "/api/workflows?size=100")["results"]}
if "Alert to RCA case" in existing:
    wid = existing["Alert to RCA case"]
    kb("PUT", f"/api/workflows/workflow/{wid}", {"yaml": YAML}); print("updated workflow", wid)
else:
    r = kb("POST", "/api/workflows", {"workflows": [{"yaml": YAML}]})
    print(r)
    wid = r["created"][0]["id"] if "created" in r else r["workflows"][0]["id"]
    print("created workflow", wid)
(H / ".workflow_id").write_text(wid)
