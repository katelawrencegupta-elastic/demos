"""Shared helpers: load .env, call Elasticsearch / Kibana, bulk index (stdlib only)."""
import json
import os
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_env():
    env = {}
    with open(os.path.join(HERE, os.environ.get("ENV_FILE", ".env"))) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = _load_env()
ES_URL = ENV["ELASTIC_URL"].rstrip("/")
API_KEY = ENV.get("ELASTIC_API_KEY", "")
if not API_KEY:
    raise SystemExit("ELASTIC_API_KEY is empty in .env")
# Serverless project endpoints share a prefix: .es. (Elasticsearch), .kb. (Kibana), .ingest. (OTLP)
KB_URL = (ENV.get("KIBANA_URL") or ES_URL.replace(".es.", ".kb.")).rstrip("/")
OTLP_URL = (ENV.get("OTLP_ENDPOINT") or ES_URL.replace(".es.", ".ingest.")).rstrip("/")
AUTH = {"Authorization": f"ApiKey {API_KEY}"}


def _call(base, method, path, body=None, headers=None, raw=None, ok=()):
    h = {**AUTH, "Content-Type": "application/json", **(headers or {})}
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            txt = r.read().decode()
            return json.loads(txt) if txt else {}
    except urllib.error.HTTPError as e:
        txt = e.read().decode()
        if e.code in ok:
            return None
        raise SystemExit(f"{method} {path} -> HTTP {e.code}: {txt[:1500]}")


def es(method, path, body=None, **kw):
    return _call(ES_URL, method, path, body, **kw)


def kb(method, path, body=None, **kw):
    return _call(KB_URL, method, path, body, headers={"kbn-xsrf": "true"}, **kw)


def esql(query):
    r = es("POST", "/_query?format=json", {"query": query})
    cols = [c["name"] for c in r["columns"]]
    return [dict(zip(cols, row)) for row in r["values"]]


def bulk(pairs, chunk=2000):
    """pairs: iterable of (data_stream, doc). op_type create is required for data streams."""
    pairs = list(pairs)
    errors = 0
    for i in range(0, len(pairs), chunk):
        lines = []
        for idx, doc in pairs[i:i + chunk]:
            lines.append(json.dumps({"create": {"_index": idx}}))
            lines.append(json.dumps(doc))
        r = es("POST", "/_bulk", raw=("\n".join(lines) + "\n").encode(),
               headers={"Content-Type": "application/x-ndjson"})
        if r.get("errors"):
            bad = [it["create"] for it in r["items"] if it["create"].get("error")]
            errors += len(bad)
            print("  bulk error sample:", json.dumps(bad[0])[:500])
    return len(pairs) - errors, errors
