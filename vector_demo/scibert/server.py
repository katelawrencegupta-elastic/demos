"""Multi-model text-embedding server for Elastic external inference endpoints.

Serves any number of HuggingFace encoder models from one VM, each on its own route, so a
Serverless project (which cannot host ML models itself) can call them as inference endpoints.

CONFIRMED WIRE CONTRACT (captured from a live Elasticsearch 9.7.0 Serverless project):
    POST <url>   {"inputs":["text", ...]}     ->  [[float, ...], ...]
    Authorization: Bearer <api_key>;  user-agent Apache-HttpAsyncClient
    On endpoint creation Elasticsearch probes with {"inputs":["how big"]} to learn dimensions.
The parser stays tolerant anyway (inputs/input/text/texts, string or array), and /v1/embeddings
is exposed so the same model can be re-registered against Elastic's `openai` service instead.

Routes:
    /embed, /                       default (first) model, TEI/HF shape
    /{alias}/embed, /{alias}        named model, TEI/HF shape
    /v1/embeddings                  default model, OpenAI shape
    /{alias}/v1/embeddings          named model, OpenAI shape
    /health                         every loaded model, its dims and pooling

MODELS env syntax:  alias=hf_model_id[:pooling], comma separated. pooling is mean|cls.
    MODELS=scibert=allenai/scibert_scivocab_uncased:mean,chemberta=seyonec/ChemBERTa-zinc-base-v1:mean
"""
import json, logging, os, threading, time
from typing import Any

import torch
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from transformers import AutoModel, AutoTokenizer

MODELS_SPEC = os.environ.get("MODELS") or f"default={os.environ.get('MODEL_ID', 'allenai/scibert_scivocab_uncased')}"
API_KEY = os.environ.get("API_KEY", "")
MAX_LEN = int(os.environ.get("MAX_LEN", "512"))
MAX_BATCH = int(os.environ.get("MAX_BATCH", "32"))
NORMALIZE = os.environ.get("NORMALIZE", "true").lower() != "false"
DEFAULT_POOLING = os.environ.get("POOLING", "mean")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scibert")
_wire = logging.getLogger("scibert.wire")
try:
    os.makedirs("/var/log/scibert", exist_ok=True)
    _h = logging.FileHandler("/var/log/scibert/wire.log")
    _h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    _wire.addHandler(_h)
    _wire.setLevel(logging.INFO)
except OSError:
    pass

torch.set_num_threads(int(os.environ.get("TORCH_THREADS", str(os.cpu_count() or 4))))

app = FastAPI(title="Multi-model embeddings")
_lock = threading.Lock()          # one torch forward pass at a time on a shared CPU box
_models: dict[str, dict[str, Any]] = {}
_default_alias = ""


def _parse_spec(spec: str) -> list[tuple[str, str, str]]:
    out = []
    for part in [p.strip() for p in spec.split(",") if p.strip()]:
        alias, _, rest = part.partition("=")
        if not rest:
            alias, rest = "default", part
        model_id, sep, pooling = rest.rpartition(":")
        # a bare "org/model" has no pooling suffix; rpartition would split the org off
        if not sep or "/" in pooling:
            model_id, pooling = rest, DEFAULT_POOLING
        out.append((alias.strip(), model_id.strip(), (pooling or DEFAULT_POOLING).strip()))
    return out


@app.on_event("startup")
def _load() -> None:
    global _default_alias
    for alias, model_id, pooling in _parse_spec(MODELS_SPEC):
        t0 = time.time()
        log.info("loading %s as '%s' (pooling=%s)", model_id, alias, pooling)
        tok = AutoTokenizer.from_pretrained(model_id)
        model = AutoModel.from_pretrained(model_id)
        model.eval()
        _models[alias] = {"tok": tok, "model": model, "model_id": model_id,
                          "pooling": pooling, "dims": int(model.config.hidden_size)}
        _default_alias = _default_alias or alias
        log.info("  loaded in %.1fs, dims=%s", time.time() - t0, _models[alias]["dims"])
    log.info("ready: %s (default=%s)", list(_models), _default_alias)


def _auth(request: Request) -> None:
    if not API_KEY:
        return
    sent = request.headers.get("authorization", "")
    token = sent[7:] if sent.lower().startswith("bearer ") else sent
    if token != API_KEY:
        raise HTTPException(status_code=401, detail="invalid api key")


def _pick(alias: str | None) -> dict[str, Any]:
    key = alias or _default_alias
    if key not in _models:
        raise HTTPException(status_code=404, detail=f"unknown model '{key}'; have {list(_models)}")
    return _models[key]


def _texts(body: Any) -> list[str]:
    """Pull the input strings out of whatever shape the caller used."""
    if isinstance(body, str):
        return [body]
    if isinstance(body, list):
        return [str(x) for x in body]
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="unsupported body")
    for key in ("inputs", "input", "text", "texts", "sentences", "query"):
        if key in body and body[key] is not None:
            v = body[key]
            if isinstance(v, str):
                return [v]
            if isinstance(v, list):
                return [str(x) for x in v]
    raise HTTPException(status_code=400, detail="no input field found (tried inputs/input/text/texts)")


def _embed(entry: dict[str, Any], texts: list[str]) -> list[list[float]]:
    if not texts:
        raise HTTPException(status_code=400, detail="empty input")
    if len(texts) > MAX_BATCH:
        raise HTTPException(status_code=413, detail=f"batch of {len(texts)} exceeds MAX_BATCH={MAX_BATCH}")
    tok, model = entry["tok"], entry["model"]
    with _lock:
        enc = tok(texts, padding=True, truncation=True, max_length=MAX_LEN, return_tensors="pt")
        with torch.inference_mode():
            hidden = model(**enc).last_hidden_state
        if entry["pooling"] == "cls":
            pooled = hidden[:, 0]
        else:
            mask = enc["attention_mask"].unsqueeze(-1).to(hidden.dtype)
            pooled = (hidden * mask).sum(1) / mask.sum(1).clamp(min=1e-9)
        if NORMALIZE:
            pooled = torch.nn.functional.normalize(pooled, p=2, dim=1)
        return pooled.tolist()


async def _body(request: Request) -> Any:
    raw = await request.body()
    hdrs = {k: v for k, v in request.headers.items() if k.lower() != "authorization"}
    _wire.info("%s %s headers=%s body=%s", request.method, request.url.path,
               json.dumps(hdrs), raw[:2000].decode("utf-8", "replace"))
    try:
        return json.loads(raw or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="body is not JSON")


@app.post("/embed")
@app.post("/")
async def embed_default(request: Request):
    _auth(request)
    return JSONResponse(_embed(_pick(None), _texts(await _body(request))))


@app.post("/{alias}/embed")
@app.post("/{alias}")
async def embed_named(alias: str, request: Request):
    _auth(request)
    return JSONResponse(_embed(_pick(alias), _texts(await _body(request))))


def _openai(entry: dict[str, Any], body: Any) -> dict[str, Any]:
    vecs = _embed(entry, _texts(body))
    return {"object": "list", "model": entry["model_id"],
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vecs)],
            "usage": {"prompt_tokens": 0, "total_tokens": 0}}


@app.post("/v1/embeddings")
async def openai_default(request: Request):
    _auth(request)
    return _openai(_pick(None), await _body(request))


@app.post("/{alias}/v1/embeddings")
async def openai_named(alias: str, request: Request):
    _auth(request)
    return _openai(_pick(alias), await _body(request))


@app.get("/health")
def health():
    return {"ok": bool(_models), "default": _default_alias,
            "normalize": NORMALIZE, "max_len": MAX_LEN, "max_batch": MAX_BATCH,
            "models": {a: {"model": e["model_id"], "dims": e["dims"], "pooling": e["pooling"]}
                       for a, e in _models.items()}}
