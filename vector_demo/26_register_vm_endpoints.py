"""Attach every model on the GCP VM to this Serverless project as an inference endpoint.

Serverless has no ML nodes (`PUT _ml/trained_models` has no handler, `GET _ml/info` refuses),
so a custom model lives outside the cluster and is reached over HTTPS. The `custom` inference
service is not offered on this project either -- `GET _inference/_services` lists neither -- so
we use `hugging_face`, whose `url` may point at any Hugging Face / TEI compatible server.

Confirmed against a live 9.7.0 Serverless project: Elasticsearch POSTs {"inputs":[...]} and
probes with {"inputs":["how big"]} on creation to discover dimensions.

Creates one endpoint per model alias: scibert -> `scibert-gcp`, chemberta -> `chemberta-gcp`.
Idempotent: an endpoint that already exists and answers correctly is left alone, because
Elasticsearch refuses to delete one that a semantic_text field is using.
"""
import json, os, sys, time, urllib.request, urllib.error
from common import call, ES, KEY

BASE = os.environ.get("SCIBERT_URL", "").rstrip("/")
VM_KEY = os.environ.get("SCIBERT_API_KEY", "")
SUFFIX = os.environ.get("SCIBERT_ENDPOINT_SUFFIX", "-gcp")
PROBE = "Graphene oxide membranes show selective ion transport under applied bias."

if not BASE or not VM_KEY:
    sys.exit("SCIBERT_URL / SCIBERT_API_KEY missing from .env -- run ./25_deploy_scibert_vm.sh first")


def wait_healthy(timeout=1200):
    """First boot installs torch and downloads every model; be patient."""
    print(f"waiting for {BASE}/health ...", flush=True)
    deadline, last = time.time() + timeout, ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/health", timeout=10) as r:
                h = json.loads(r.read())
            if h.get("ok") and h.get("models"):
                for a, m in h["models"].items():
                    print(f"  {a:<10} {m['model']}  dims={m['dims']} pooling={m['pooling']}")
                return h
            last = f"loading ({h})"
        except Exception as e:                      # noqa: BLE001 - boot produces many transient errors
            last = type(e).__name__ + ": " + str(e)[:80]
        print(f"  ...{last}", flush=True)
        time.sleep(15)
    sys.exit(f"VM never became healthy: {last}")


def http(method, path, body=None, timeout=180):
    req = urllib.request.Request(
        ES + path, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"ApiKey {KEY}", "Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:400]


def direct_check(route):
    req = urllib.request.Request(
        f"{BASE}{route}", data=json.dumps({"inputs": [PROBE]}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {VM_KEY}"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        return len(json.loads(r.read())[0])


def ensure(alias, route, want_dims):
    eid = f"{alias}{SUFFIX}"
    code, existing = http("GET", f"/_inference/text_embedding/{eid}")
    if code == 200:
        url = existing["endpoints"][0]["service_settings"].get("url", "")
        dims = existing["endpoints"][0]["service_settings"].get("dimensions")
        if url == f"{BASE}{route}" and dims == want_dims:
            print(f"  {eid}: already correct ({dims} dims) -- left alone")
            return eid
        print(f"  {eid}: exists but points at {url} ({dims} dims); recreating")
        c, body = http("DELETE", f"/_inference/text_embedding/{eid}")
        if c != 200:
            print(f"  !! cannot delete {eid}: {body}")
            print(f"     a semantic_text field is probably using it; reindex or pick another alias")
            return None

    code, body = http("PUT", f"/_inference/text_embedding/{eid}",
                      {"service": "hugging_face",
                       "service_settings": {"api_key": VM_KEY, "url": f"{BASE}{route}"}})
    if code != 200:
        print(f"  !! {eid} rejected: {body}")
        return None
    ss = body.get("service_settings", {})
    print(f"  {eid}: created -> {ss.get('url')} dims={ss.get('dimensions')} similarity={ss.get('similarity')}")
    return eid


def main():
    health = wait_healthy()
    default = health["default"]
    created = []
    print("\nregistering endpoints:")
    for alias, meta in health["models"].items():
        # the default model also answers on /embed; named models need their own route
        route = "/embed" if alias == default else f"/{alias}/embed"
        dims = direct_check(route)
        if dims != meta["dims"]:
            print(f"  !! {alias}: VM route {route} returned {dims} dims, health says {meta['dims']}")
            continue
        eid = ensure(alias, route, dims)
        if eid:
            created.append(eid)

    print("\nverifying through Elasticsearch:")
    for eid in created:
        code, out = http("POST", f"/_inference/text_embedding/{eid}", {"input": PROBE}, timeout=300)
        if code != 200:
            print(f"  {eid}: FAILED {out}")
            continue
        print(f"  {eid}: {len(out['text_embedding'][0]['embedding'])} dims OK")
    if not created:
        sys.exit("no endpoints registered")
    print(f"\nready: {', '.join(created)}")


if __name__ == "__main__":
    main()
