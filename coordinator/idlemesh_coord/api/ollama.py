"""Ollama-compatible endpoints (S7.4): /api/chat, /api/generate, /api/tags, /api/pull, plus /api/show, /api/ps
and /api/version, which Ollama clients call around them.

Requests go through the same admission, fair queue and scheduler as /v1 and the web chat, and need the same
application credential as a Bearer token (an Ollama client passes it as a header). Responses follow Ollama's
wire format: newline-delimited JSON when streaming (the default), one JSON object otherwise, with durations in
nanoseconds. Model names may carry Ollama's ":latest" tag, which is ignored.

/api/pull never downloads anything a person has not accepted (D-10, S7.5): it succeeds for a model the group
already has, follows an add an administrator started, and otherwise refuses with the way to add the model and
accept its licence.
"""
import asyncio
import json
import time
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from ..catalog import CATALOG
from ..domain.access import Principal, Visibility
from ..scheduler import DEFAULT_MODEL
from .auth import current
from .compat import KEEPALIVE_S
from .errors import ApiError
from .schemas import RequestIn

VERSION = "0.6.0-idlemesh"
UNSUPPORTED = {"images", "format", "tools", "template", "raw", "context", "suffix"}
TERMINAL = ("completed", "failed", "cancelled")


def _name(model: str | None) -> str:
    if not model or not isinstance(model, str):
        raise ApiError(400, "INVALID_FIELDS", "model is required.")
    return model[:-7] if model.endswith(":latest") else model


def _require_credential(p: Principal) -> None:
    if p.via != "credential":
        raise ApiError(401, "UNAUTHENTICATED", "Use an application credential as a Bearer token.")


def _ts(t: float | None = None) -> str:
    return datetime.fromtimestamp(t or time.time(), timezone.utc).isoformat().replace("+00:00", "Z")


def _details(spec) -> dict:
    return {"format": spec.fmt if spec else "gguf", "family": "", "families": None,
            "parameter_size": f"{spec.total_params_b:g}B" if spec else "", "quantization_level": ""}


def _request(body: dict, messages: list[dict]) -> RequestIn:
    # Clients send some of these empty on every request (the official client sends "tools": []); only a value
    # that asks for the feature is refused.
    bad = sorted(k for k in set(body) & UNSUPPORTED if body[k])
    if bad:
        raise ApiError(400, "UNSUPPORTED_FIELD", f"Unsupported fields: {', '.join(bad)}.")
    opts = body.get("options") or {}
    if not isinstance(opts, dict):
        raise ApiError(400, "INVALID_FIELDS", "options must be an object.")
    for m in messages:
        if not isinstance(m, dict) or not isinstance(m.get("content"), str) or m.get("images") or m.get("tool_calls"):
            raise ApiError(400, "UNSUPPORTED_FIELD", "Only text messages are supported.")
    num_predict = opts.get("num_predict")
    try:
        return RequestIn(model=_name(body.get("model")),
                         messages=[{"role": m.get("role", "user"), "content": m["content"]} for m in messages],
                         visibility=Visibility.PRIVATE,
                         max_output_tokens=num_predict if isinstance(num_predict, int) and num_predict > 0 else None,
                         temperature=opts.get("temperature"), seed=opts.get("seed"))
    except (ValidationError, ValueError) as e:
        raise ApiError(400, "INVALID_FIELDS", "Invalid field values: " + "; ".join(
            ".".join(str(x) for x in err["loc"]) for err in getattr(e, "errors", lambda: [])()) or "invalid")


def _final(app, rid: str, model: str, started: float, final: dict, extra: dict) -> dict:
    """Ollama's closing object, with durations from the request's performance record (S7.6)."""
    rec = app.state.store.one("SELECT ttft_ms, duration_ms, queue_wait_ms, prompt_tokens, completion_tokens"
                              " FROM inference_events WHERE request_id = ?", (rid,)) or {}
    ms = lambda k: int((rec[k] or 0) * 1e6) if rec and rec[k] is not None else 0  # noqa: E731
    usage = final["payload"].get("usage", {})
    return {"model": model, "created_at": _ts(), "done": True,
            "done_reason": final["payload"].get("finish_reason") or "stop", **extra,
            "total_duration": int((time.perf_counter() - started) * 1e9), "load_duration": ms("queue_wait_ms"),
            "prompt_eval_count": usage.get("prompt_tokens", 0), "prompt_eval_duration": ms("ttft_ms"),
            "eval_count": usage.get("completion_tokens", 0),
            "eval_duration": max(0, ms("duration_ms") - ms("ttft_ms")), "difa_request_id": rid}


async def _respond(request: Request, p: Principal, req: RequestIn, stream: bool, chat: bool):
    from .app import admit_request  # local import avoids a cycle
    admitted = admit_request(request, p, req)
    rid = admitted["request_id"]
    ch = request.app.state.scheduler.channels[rid]
    started, model = time.perf_counter(), req.model  # perf_counter: time.time ticks too coarsely on Windows

    def piece(text: str) -> dict:
        body = {"message": {"role": "assistant", "content": text}} if chat else {"response": text}
        return {"model": model, "created_at": _ts(), **body, "done": False}

    def closing(final: dict) -> dict:
        extra = {"message": {"role": "assistant", "content": ""}} if chat else {"response": ""}
        return _final(request.app, rid, model, started, final, extra)

    def error(ev: dict) -> dict:
        pl = ev["payload"]
        return {"error": pl.get("message", "The request did not complete."), "code": pl.get("code", "CANCELLED"),
                **({"reference": pl["reference"]} if pl.get("reference") else {})}

    if stream:
        async def lines():
            i = 0
            while True:
                if i >= len(ch.events):
                    if ch.done:
                        return
                    if not await ch.wait_for_new(KEEPALIVE_S):
                        yield json.dumps(piece("")) + "\n"  # a long silence would let a firewall drop the connection
                    continue
                ev = ch.events[i]
                i += 1
                if ev["type"] == "token":
                    yield json.dumps(piece(ev["payload"]["text"])) + "\n"
                elif ev["type"] == "completed":
                    yield json.dumps(closing(ev)) + "\n"
                    return
                elif ev["type"] in ("failed", "cancelled"):
                    yield json.dumps(error(ev)) + "\n"  # never a success marker after an error (spec 9.3)
                    return
        return StreamingResponse(lines(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-DIFA-Request-Id": rid})

    text: list[str] = []
    settings = request.app.state.settings

    async def collect():
        async for ev in ch.iterate():
            if ev["type"] == "token":
                text.append(ev["payload"]["text"])
            elif ev["type"] in TERMINAL:
                return ev
    try:
        final = await asyncio.wait_for(collect(), timeout=settings.wait_deadline_s + settings.active_deadline_s)
    except asyncio.TimeoutError:
        request.app.state.scheduler.cancel(p.group_id, rid)
        raise ApiError(504, "DEADLINE", "The request did not finish within its deadline.", True)
    if final["type"] != "completed":
        pl = final["payload"]
        raise ApiError(503 if pl.get("retryable", True) else 500, pl.get("code", "CANCELLED"),
                       pl.get("message", "The request did not complete."), pl.get("retryable", True),
                       reference=pl.get("reference"))
    out = closing(final)
    if chat:
        out["message"]["content"] = "".join(text)
    else:
        out["response"] = "".join(text)
    return out


def _available(app, group_id: str) -> dict:
    """name -> (spec, size, digest, modified) for every model the group can use."""
    from .replicas import model_entry
    out = {}
    for r in app.state.store.all("SELECT name, nbytes, sha256, added_at FROM models WHERE group_id = ?"
                                 " AND removed_at IS NULL", (group_id,)):
        out[r["name"]] = (model_entry(app, group_id, r["name"])[0], r["nbytes"], r["sha256"], r["added_at"])
    for name, spec in CATALOG.items():
        if not spec.synthetic or name in {s.model for g in app.state.scheduler.groups.values()
                                          for s in g.deployments.values()}:
            out.setdefault(name, (spec, None, "", None))
    return out


def register(app: FastAPI) -> None:
    @app.get("/api/version", tags=["ollama"])
    async def version():
        """Ollama clients ask for this first. It reveals nothing about the group."""
        return {"version": VERSION}

    @app.get("/api/tags", tags=["ollama"])
    async def tags(request: Request, p: Principal = Depends(current)):
        """Models the group can use: its own (S7.5) and the catalog's real ones."""
        _require_credential(p)
        models = []
        for name, (spec, size, digest, modified) in sorted(_available(request.app, p.group_id).items()):
            models.append({"name": f"{name}:latest", "model": f"{name}:latest", "modified_at": modified or _ts(0),
                           "size": size or 0, "digest": digest or "", "details": _details(spec)})
        return {"models": models}

    @app.get("/api/ps", tags=["ollama"])
    async def ps(request: Request, p: Principal = Depends(current)):
        """Models with a ready deployment now (replicas or split)."""
        _require_credential(p)
        g = request.app.state.scheduler.group(p.group_id)
        seen = {}
        for s in g.deployments.values():
            seen.setdefault(s.model, s)
        return {"models": [{"name": f"{m}:latest", "model": f"{m}:latest", "size": 0, "digest": "",
                            "details": _details(CATALOG.get(m)), "expires_at": _ts(time.time() + 3600),
                            "size_vram": 0} for m in sorted(seen)]}

    @app.post("/api/show", tags=["ollama"])
    async def show(request: Request, p: Principal = Depends(current)):
        _require_credential(p)
        body = await _json(request)
        name = _name(body.get("model") or body.get("name"))
        hit = _available(request.app, p.group_id).get(name)
        if not hit:
            raise ApiError(404, "NOT_FOUND", f"model '{name}' not found")
        spec = hit[0]
        lic = request.app.state.store.one("SELECT license FROM models WHERE group_id = ? AND name = ?",
                                          (p.group_id, name))
        from ..catalog import MODEL_FILES
        return {"license": lic["license"] if lic else (MODEL_FILES.get(name) or {}).get("license", ""),
                "modelfile": "", "parameters": "", "template": "", "details": _details(spec),
                "model_info": {"general.parameter_count": int(spec.total_params_b * 1e9),
                               "block_count": spec.layers, "context_length": spec.max_context_tokens},
                "capabilities": ["completion"]}

    @app.post("/api/chat", tags=["ollama"])
    async def chat(request: Request, p: Principal = Depends(current)):
        _require_credential(p)
        body = await _json(request)
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ApiError(400, "INVALID_FIELDS", "messages must be a non-empty list.")
        return await _respond(request, p, _request(body, messages), body.get("stream", True) is not False, chat=True)

    @app.post("/api/generate", tags=["ollama"])
    async def generate(request: Request, p: Principal = Depends(current)):
        _require_credential(p)
        body = await _json(request)
        prompt = body.get("prompt")
        if not isinstance(prompt, str):
            raise ApiError(400, "INVALID_FIELDS", "prompt must be a string.")
        if not prompt:  # Ollama loads the model and returns at once on an empty prompt
            name = _name(body.get("model"))
            return {"model": name, "created_at": _ts(), "response": "", "done": True, "done_reason": "load"}
        messages = ([{"role": "system", "content": body["system"]}] if isinstance(body.get("system"), str) else []) \
            + [{"role": "user", "content": prompt}]
        return await _respond(request, p, _request({k: v for k, v in body.items() if k not in ("prompt", "system")},
                                                   messages), body.get("stream", True) is not False, chat=False)

    @app.post("/api/pull", tags=["ollama"])
    async def pull(request: Request, p: Principal = Depends(current)):
        """Succeeds for a model the group has; follows an add in progress; refuses anything not accepted (D-10)."""
        _require_credential(p)
        body = await _json(request)
        name = _name(body.get("model") or body.get("name"))
        a = request.app
        stream = body.get("stream", True) is not False
        if name not in _available(a, p.group_id) and name != DEFAULT_MODEL:
            pending = a.state.model_pulls.get((p.group_id, name))
            if not pending:
                raise ApiError(409, "LICENSE_NOT_ACCEPTED",
                               f"model '{name}' has not been added to this group. An administrator adds it and "
                               f"accepts its licence first: POST /api/v1/groups/{p.group_id}/models "
                               f"(source, license, accept_license: true).")

            async def follow():
                while True:
                    pl = a.state.model_pulls.get((p.group_id, name)) or {"state": "failed", "error": "removed"}
                    if pl["state"] == "ready":
                        yield json.dumps({"status": "success"}) + "\n"
                        return
                    if pl["state"] == "failed":
                        yield json.dumps({"error": pl.get("error") or "the add failed"}) + "\n"
                        return
                    yield json.dumps({"status": f"{pl['state']} {name}", "digest": "",
                                      "total": pl.get("bytes_total") or 0, "completed": pl.get("bytes_done", 0)}) + "\n"
                    await asyncio.sleep(1)
            if stream:
                return StreamingResponse(follow(), media_type="application/x-ndjson")
            last = None
            async for line in follow():
                last = json.loads(line)
            if "error" in last:
                raise ApiError(502, "MODEL_PULL_FAILED", last["error"])
            return last
        if stream:
            async def done():
                yield json.dumps({"status": "success"}) + "\n"
            return StreamingResponse(done(), media_type="application/x-ndjson")
        return {"status": "success"}


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise ApiError(400, "INVALID_JSON", "Body is not valid JSON.")
    if not isinstance(body, dict):
        raise ApiError(400, "INVALID_FIELDS", "Body must be a JSON object.")
    return body
