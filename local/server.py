from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from local.runtime import GRID_TYPE
from shared.media import media_gating


NODE_TTL_SECONDS = 60
ENGINE_TIMEOUT_SECONDS = 600


class NodeCreateRequest(BaseModel):
    role: Literal["engine", "app", "both"] = "app"
    name: str | None = None


class NodeUpdateRequest(BaseModel):
    role: Literal["engine", "app", "both"] = "engine"
    models: list[str] = Field(default_factory=list)
    endpoint_url: str | None = None
    media_url: str | None = None
    pricing: dict[str, Any] = Field(default_factory=dict)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    load: dict[str, Any] = Field(default_factory=dict)
    name: str | None = None
    # advertised model → the name the engine answers to (`--advertise-as` maps a consumer-facing alias
    # back to the engine's real model name). Empty means identity; only external `--at` aliases differ.
    upstream: dict[str, str] = Field(default_factory=dict)


class HeartbeatRequest(BaseModel):
    node_id: str
    load: dict[str, Any] = Field(default_factory=dict)


@dataclass
class Node:
    node_id: str
    role: str
    models: list[str] = field(default_factory=list)
    endpoint_url: str | None = None
    media_url: str | None = None
    pricing: dict[str, Any] = field(default_factory=dict)
    capabilities: dict[str, Any] = field(default_factory=dict)
    load: dict[str, Any] = field(default_factory=dict)
    name: str | None = None
    upstream: dict[str, str] = field(default_factory=dict)
    first_seen_at: str = field(default_factory=lambda: _utc_now_iso())
    last_heartbeat: float = field(default_factory=time.time)

    def public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["last_heartbeat_at"] = datetime.fromtimestamp(
            self.last_heartbeat,
            timezone.utc,
        ).isoformat()
        data["ttl_seconds"] = NODE_TTL_SECONDS
        return data


def create_app(*, grid_id: str, grid_name: str) -> FastAPI:
    app = FastAPI(
        title="Grid Local Signaling Server",
        description="Unauthenticated local-only engine discovery and OpenAI-compatible request proxy.",
        version="0.1.0",
    )
    app.state.nodes = {}
    app.state.grid_id = grid_id
    app.state.grid_name = grid_name

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/")
    async def root():
        return _grid_info(app)

    @app.get("/grid/info")
    async def grid_info():
        return _grid_info(app)

    @app.post("/nodes")
    async def create_node(req: NodeCreateRequest):
        node_id = str(uuid.uuid4())
        node = Node(node_id=node_id, role=req.role, name=req.name)
        _nodes(app)[node_id] = node
        return {"node_id": node_id, "role": req.role}

    @app.put("/nodes/{node_id}")
    async def update_node(node_id: str, req: NodeUpdateRequest):
        if req.role in ("engine", "both") and not req.models:
            raise HTTPException(status_code=400, detail="at least one model is required for engines")
        if req.role in ("engine", "both"):
            media_models = [model for model in req.models if _is_media_model(model, req.capabilities)]
            text_models = [model for model in req.models if model not in set(media_models)]
            if text_models and not req.endpoint_url:
                raise HTTPException(status_code=400, detail="endpoint_url is required for text engines")
            if media_models and not req.media_url:
                raise HTTPException(status_code=400, detail="media_url is required for media engines")
        existing = _nodes(app).get(node_id)
        node = existing or Node(node_id=node_id, role=req.role)
        node.role = req.role
        node.models = list(dict.fromkeys(req.models))
        node.endpoint_url = req.endpoint_url.rstrip("/") if req.endpoint_url else None
        node.media_url = req.media_url.rstrip("/") if req.media_url else None
        node.pricing = dict(req.pricing)
        node.capabilities = dict(req.capabilities)
        node.load = dict(req.load)
        node.name = req.name
        node.upstream = dict(req.upstream)
        node.last_heartbeat = time.time()
        _nodes(app)[node_id] = node
        return {"status": "updated", "node": node.public_dict()}

    @app.post("/nodes/heartbeat")
    async def heartbeat(req: HeartbeatRequest):
        node = _nodes(app).get(req.node_id)
        if not node:
            raise HTTPException(status_code=404, detail="node not found")
        node.load = dict(req.load)
        node.last_heartbeat = time.time()
        return {"ttl_seconds": NODE_TTL_SECONDS}

    @app.delete("/nodes/{node_id}")
    async def unregister(node_id: str):
        removed = _nodes(app).pop(node_id, None)
        if not removed:
            raise HTTPException(status_code=404, detail="node not found")
        return {"status": "unregistered"}

    @app.get("/nodes/discover")
    async def discover(model: str | None = None):
        return {"engines": [_engine_dict(p) for p in _active_engines(app, model)]}

    @app.get("/v1/models")
    async def models():
        created = int(time.time())
        seen: set[str] = set()
        data = []
        for engine in _active_engines(app):
            for model in engine.models:
                if model in seen:
                    continue
                seen.add(model)
                data.append({"id": model, "object": "model", "created": created, "owned_by": "lan"})
        return {"object": "list", "data": data}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        return await _proxy_openai(app, "chat/completions", request)

    @app.post("/v1/completions")
    async def completions(request: Request):
        return await _proxy_openai(app, "completions", request)

    @app.post("/v1/responses")
    async def responses(request: Request):
        return await _proxy_openai(app, "responses", request)

    @app.post("/v1/feedback")
    async def feedback(request: Request):
        """What the human did with an answer — the one signal that makes unattended training honest.

        An app quotes back the `X-Grid-Request-Id` it received and says whether the answer was sent
        as-is, edited (with the corrected text — the most valuable row we can store), or discarded.
        No-ops when capture is off, so instrumenting an app is safe before anyone opts in.
        """
        try:
            payload = json.loads(await request.body() or b"{}")
        except json.JSONDecodeError:
            return _openai_error(400, "Request body is not valid JSON", "invalid_json")
        if not isinstance(payload, dict):
            return _openai_error(400, "Request body must be a JSON object", "invalid_request")
        request_id = payload.get("request_id") or payload.get("id")
        verdict = payload.get("verdict")
        if not isinstance(request_id, str) or not request_id:
            return _openai_error(400, "request_id is required", "invalid_request")

        from train.capture import VERDICTS, load_policy, record_feedback

        if not isinstance(verdict, str) or verdict not in VERDICTS:
            return _openai_error(
                400, f"verdict must be one of: {', '.join(VERDICTS)}", "invalid_request"
            )
        if not load_policy().enabled:
            # Not an error: an instrumented app shouldn't break because the owner hasn't opted in.
            return {"stored": False, "reason": "collecting is off on this grid"}
        final_text = payload.get("final_text")
        stored = record_feedback(
            request_id, verdict,
            final_text=final_text if isinstance(final_text, str) else "",
        )
        return {"stored": bool(stored)}

    @app.post("/v1/media/image/generate")
    async def media_image_generate(request: Request):
        path = "media/image/generate"
        return await _proxy_media(app, path, media_gating.ENDPOINT_MODELS[path], request)

    @app.post("/v1/media/image/edit")
    async def media_image_edit(request: Request):
        path = "media/image/edit"
        return await _proxy_media(app, path, media_gating.ENDPOINT_MODELS[path], request)

    @app.post("/v1/media/video/i2v")
    async def media_i2v(request: Request):
        path = "media/video/i2v"
        return await _proxy_media(app, path, media_gating.ENDPOINT_MODELS[path], request)

    return app


async def _proxy_openai(app: FastAPI, endpoint_path: str, request: Request) -> Response:
    raw_body = await request.body()
    try:
        body = json.loads(raw_body or b"{}")
    except json.JSONDecodeError:
        return _openai_error(400, "Request body is not valid JSON", "invalid_json")
    if not isinstance(body, dict):
        return _openai_error(400, "Request body must be a JSON object", "invalid_request")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        return _openai_error(400, "model is required", "invalid_request")

    engine = _choose_engine(app, model)
    if not engine:
        return _openai_error(503, f"No active local engine for model {model!r}", "engine_unavailable")

    # An external engine advertised under `--advertise-as` only knows its real model name; rewrite the
    # body's model alias→real before forwarding. Re-serialise only when it differs — otherwise forward
    # the original bytes untouched (no mapping / built-in / no alias, where advertised == real).
    upstream_model = engine.upstream.get(model)
    if upstream_model and upstream_model != model:
        raw_body = json.dumps({**body, "model": upstream_model}).encode()

    url = f"{engine.endpoint_url.rstrip('/')}/{endpoint_path}"
    headers = {"content-type": request.headers.get("content-type", "application/json")}
    timeout = httpx.Timeout(ENGINE_TIMEOUT_SECONDS, read=None if body.get("stream") else ENGINE_TIMEOUT_SECONDS)

    if body.get("stream"):
        client = httpx.AsyncClient(timeout=timeout)
        engine_request = client.build_request("POST", url, content=raw_body, headers=headers)
        try:
            engine_response = await client.send(engine_request, stream=True)
        except httpx.RequestError as exc:
            await client.aclose()
            return _openai_error(502, f"Engine request failed: {exc}", "engine_error")

        # Streamed answers are captured too. Every chat interface streams, so skipping this branch
        # meant the autopilot never saw the traffic that matters most. The accumulator is bounded
        # and the store happens after the last chunk has already reached the client, so nothing
        # here can slow a stream down.
        collector = _StreamCollector(body) if _capture_enabled() else None

        async def stream_response():
            try:
                # The app receives no Content-Encoding header, so decode compressed chunks here.
                async for chunk in engine_response.aiter_bytes():
                    if collector is not None:
                        collector.feed(chunk)
                    yield chunk
            finally:
                await engine_response.aclose()
                await client.aclose()
                if collector is not None:
                    collector.store()

        headers_stream = {}
        if collector is not None:
            headers_stream["X-Grid-Request-Id"] = collector.request_id

        return StreamingResponse(
            stream_response(),
            status_code=engine_response.status_code,
            media_type=engine_response.headers.get("content-type", "text/event-stream"),
            headers=headers_stream or None,
        )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            engine_response = await client.post(url, content=raw_body, headers=headers)
    except httpx.RequestError as exc:
        return _openai_error(502, f"Engine request failed: {exc}", "engine_error")

    headers_out = {}
    if engine_response.status_code == 200:
        # Learning from the work the grid is already doing (train/capture.py). Off unless the owner
        # turned it on, local-file-only, and wrapped so that nothing about it can fail a customer's
        # request — a capture problem must cost an example, never an answer.
        # X-Grid-Ref ties this answer to the record it is about (a ticket, a deal), so the
        # nightly cycle can ask that system what happened instead of waiting to be told.
        captured = _capture_exchange(body, engine_response,
                                     request.headers.get("x-grid-ref", ""))
        if captured:
            # The id an app quotes back on POST /v1/feedback to say what the human did with this
            # answer — the signal that makes unattended training honest.
            headers_out["X-Grid-Request-Id"] = captured

    return Response(
        content=engine_response.content,
        status_code=engine_response.status_code,
        media_type=engine_response.headers.get("content-type", "application/json"),
        headers=headers_out or None,
    )


# A body larger than this is a file dump, not a training example — and parsing multi-megabyte JSON
# a second time to look at it would be work done on a customer's request for nothing.
_MAX_CAPTURE_BODY = 256 * 1024


def _capture_enabled() -> bool:
    try:
        from train.capture import load_policy

        return load_policy().enabled
    except Exception:  # noqa: BLE001 — never let this decide anything about serving
        return False


class _StreamCollector:
    """Reassembles a streamed answer so it can become a training example.

    Two rules make this safe on a serving path: the buffer is bounded (a long stream stops being a
    candidate example rather than growing without limit), and nothing is stored until after the
    final chunk has been handed to the client.
    """

    def __init__(self, body: dict, limit: int = 16_000) -> None:
        self.request_id = uuid.uuid4().hex[:16]
        self._prompt = _prompt_text(body)
        self._model = str(body.get("model") or "")
        self._parts: list[str] = []
        self._size = 0
        self._limit = limit

    def feed(self, chunk: bytes) -> None:
        if self._size >= self._limit:
            return
        try:
            text = chunk.decode("utf-8", errors="ignore")
        except Exception:  # noqa: BLE001
            return
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                delta = json.loads(payload)
            except json.JSONDecodeError:
                continue
            piece = _stream_delta(delta)
            if piece:
                self._parts.append(piece)
                self._size += len(piece)

    def store(self) -> None:
        try:
            from train.capture import clip, record

            answer = clip("".join(self._parts))
            if self._prompt and answer:
                record(clip(self._prompt), answer, model=self._model,
                       request_id=self.request_id)
        except Exception:  # noqa: BLE001 — a capture problem costs an example, never a response
            return


def _stream_delta(payload: dict) -> str:
    """The text in one streamed chunk, whichever dialect it arrived in."""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    delta = first.get("delta")
    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
        return delta["content"]
    if isinstance(first.get("text"), str):
        return first["text"]
    return ""


def _capture_exchange(body: dict, engine_response: httpx.Response, ref: str = "") -> str | None:
    """Best-effort: store this prompt/answer pair if capture is enabled. Never raises, never waits.

    The expensive parts (redaction, the append) happen on capture's own writer thread; what runs
    here is a policy check, one JSON parse of a bounded body, and two string clips.
    """
    try:
        from train.capture import clip, load_policy, record

        policy = load_policy()
        if not policy.enabled:
            return None
        if len(engine_response.content) > _MAX_CAPTURE_BODY:
            return None
        prompt = clip(_prompt_text(body))
        answer = clip(_answer_text(engine_response.json()))
        if not prompt or not answer:
            return None
        return record(prompt, answer, model=str(body.get("model") or ""), policy=policy,
                      ref=ref)
    except Exception:  # noqa: BLE001 — serving must be unaffected by anything in here
        return None


def _prompt_text(body: dict) -> str:
    """The request's text, whichever dialect it arrived in."""
    prompt = body.get("prompt")
    if isinstance(prompt, str):
        return prompt
    messages = body.get("messages")
    if isinstance(messages, list):
        # The last user turn is the work; earlier turns are context we don't train on directly.
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                content = message.get("content")
                if isinstance(content, str):
                    return content
    return ""


def _answer_text(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    if isinstance(first.get("text"), str):
        return first["text"]
    message = first.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        return message["content"]
    return ""


async def _proxy_media(
    app: FastAPI,
    endpoint_path: str,
    default_model: str,
    request: Request,
) -> Response:
    raw_body = await request.body()

    try:
        body = json.loads(raw_body or b"{}")
    except json.JSONDecodeError:
        return _openai_error(400, "Request body is not valid JSON", "invalid_json")

    if not isinstance(body, dict):
        return _openai_error(400, "Request body must be a JSON object", "invalid_request")

    model = body.get("model") or default_model
    if not isinstance(model, str):
        return _openai_error(400, "model must be a string", "invalid_request")

    # Only a built-in name can be checked against the route; a non-builtin (an API media model) is
    # not this proxy's to validate — it either resolves to an engine below or 503s.
    if media_gating.is_builtin_model(model) and media_gating.endpoint_for_model(model) != endpoint_path:
        return _openai_error(
            400,
            f"Model {model!r} does not serve this endpoint. "
            f"/v1/{endpoint_path} serves {default_model!r}.",
            "invalid_request",
        )

    # media=True: only engines that actually advertise a media URL are candidates, so a text-only
    # or stale registration of the same model can never win the pick and 503 a healthy grid.
    engine = _choose_engine(app, model, media=True)

    if not engine:
        return _openai_error(503, f"No active local media engine for {model!r}", "engine_unavailable")

    client = httpx.AsyncClient(timeout=httpx.Timeout(ENGINE_TIMEOUT_SECONDS, read=None))
    media_request = client.build_request(
        "POST",
        f"{engine.media_url.rstrip('/')}/{endpoint_path}",
        content=raw_body,
        headers={"content-type": request.headers.get("content-type", "application/json")},
    )
    try:
        engine_response = await client.send(media_request, stream=True)
    except httpx.RequestError as exc:
        await client.aclose()
        return _openai_error(502, f"Engine media request failed: {exc}", "engine_error")

    async def stream_response():
        try:
            async for chunk in engine_response.aiter_raw():
                yield chunk
        finally:
            await engine_response.aclose()
            await client.aclose()

    return StreamingResponse(
        stream_response(),
        status_code=engine_response.status_code,
        media_type=engine_response.headers.get("content-type", "text/event-stream"),
    )


def _is_media_model(model: str, capabilities: dict[str, Any]) -> bool:
    """Whether an advertised model is served over the media routes rather than `/v1/chat`.

    The engine's own capability envelope decides (``endpoints: ["media"]``) — that is what the
    engine advertises for BOTH built-in and API media models, and it is what the relay uses in
    remote mode. The `comfyui:` prefix is the fallback for an engine that sent no capabilities,
    which is every pre-existing local media engine; keying off the prefix ALONE would classify a
    vendor media model (`doggi:*`) as a text engine and demand an `endpoint_url` it has no use for.
    """
    entry = ((capabilities or {}).get("models") or {}).get(model) or {}
    endpoints = entry.get("endpoints")
    if isinstance(endpoints, list) and endpoints:
        return "media" in endpoints
    return media_gating.is_builtin_model(model)


def _grid_info(app: FastAPI) -> dict[str, Any]:
    return {
        "grid_id": app.state.grid_id,
        "name": app.state.grid_name,
        "grid_type": GRID_TYPE,
        "auth_required": False,
        "lan_only": True,
        "node_ttl_seconds": NODE_TTL_SECONDS,
        "engines_online": len(_active_engines(app)),
    }


def _nodes(app: FastAPI) -> dict[str, Node]:
    return app.state.nodes


def _active_engines(app: FastAPI, model: str | None = None) -> list[Node]:
    now = time.time()
    engines: list[Node] = []
    stale_ids: list[str] = []
    for node_id, node in _nodes(app).items():
        if now - node.last_heartbeat > NODE_TTL_SECONDS:
            stale_ids.append(node_id)
            continue
        if node.role not in ("engine", "both"):
            continue
        if model and model not in node.models:
            continue
        engines.append(node)
    for node_id in stale_ids:
        _nodes(app).pop(node_id, None)
    engines.sort(key=lambda item: (_load_score(item.load), item.last_heartbeat))
    return engines


def _choose_engine(app: FastAPI, model: str, *, media: bool = False) -> Node | None:
    """The least-loaded live engine serving ``model``.

    ``media=True`` additionally requires an advertised ``media_url``. Without that filter, an engine
    that lists a media model but cannot serve it — a text-only registration, or a stale node left by
    an older/hand-rolled registration — can win the pick purely on load and turn a working grid into
    a hard 503, even while a healthy media engine sits right beside it.
    """
    engines = _active_engines(app, model)
    if media:
        engines = [engine for engine in engines if engine.media_url]
    return engines[0] if engines else None


def _engine_dict(node: Node) -> dict[str, Any]:
    data = node.public_dict()
    data.pop("last_heartbeat", None)
    return data


def _load_score(load: dict[str, Any]) -> float:
    active = load.get("active_tasks")
    if isinstance(active, (int, float)) and active >= 0:
        return float(active)
    return 0.0


def _openai_error(status_code: int, message: str, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": "invalid_request_error" if status_code < 500 else "server_error",
                "param": None,
                "code": code,
            }
        },
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
