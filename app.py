"""
app.py — Vobiz XML streaming server backed by the Gemini Live API
=================================================================

    GET/POST /answer         the XML Vobiz executes when the call is answered
    WS       /ws             the bidirectional media stream <Stream> connects to
    POST     /stream-status  <Stream statusCallbackUrl> — StartStream,
                             PlayedStream, StopStream
    POST     /hangup         the call's hangup_url
    GET      /health         public URL and resolved agent configuration
    GET      /calls          transcripts and stream events, newest first

Run it, then place a call with `python call.py`. Inbound works too — point a
Vobiz number's answer URL at /answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl

import requests
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")

import gemini_live  # noqa: E402  — reads its configuration from env at import

HTTP_PORT = int(os.getenv("HTTP_PORT", "8000"))
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
NGROK_DOMAIN = os.getenv("NGROK_DOMAIN", "").strip()

# Vobiz -> app. Gemini Live wants 16 kHz PCM, so 16 kHz here means the caller's
# audio reaches the model untouched. Do NOT set 24000: inbound L16/24000 is
# accepted by the XML parser but never produces a usable media stream.
STREAM_CONTENT_TYPE = os.getenv("STREAM_CONTENT_TYPE", "audio/x-l16;rate=16000")

GREETING_XML = os.getenv("GREETING_XML", "").strip()

DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s — %(message)s"
)
logger = logging.getLogger("app")

BASE_URL = PUBLIC_URL           # resolved at startup: PUBLIC_URL or the ngrok tunnel
CALLS: list[dict] = []          # newest first, capped
MAX_CALLS = 50


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def xe(value: str) -> str:
    """
    XML-escape a value.

    A URL with two query parameters contains a bare `&`, which is not valid
    XML. Vobiz rejects the whole document — nothing in the HTTP response says
    so, it shows up only as CDR `hangup_cause_name: "Invalid Answer XML"` and
    the call drops about a second after answer.
    """
    return escape(str(value), quote=True)


def ws_url(path: str) -> str:
    raw = BASE_URL.replace("https://", "wss://").replace("http://", "ws://") + path
    return xe(raw)


def url(path: str) -> str:
    return f"{BASE_URL}{path}"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


async def call_params(request: Request) -> dict:
    """Vobiz posts form-encoded call parameters; GET puts them in the query."""
    params = dict(request.query_params)
    if request.method == "POST":
        body = (await request.body()).decode(errors="replace")
        content_type = request.headers.get("content-type", "")
        if "json" in content_type:
            try:
                params.update(json.loads(body or "{}"))
            except json.JSONDecodeError:
                pass
        else:
            params.update(dict(parse_qsl(body)))
    return params


def record(call_uuid: str, kind: str, payload: dict):
    """Append to the in-memory log for /calls, keyed by CallUUID."""
    call_uuid = call_uuid or "unknown"
    for entry in CALLS:
        if entry["call_uuid"] == call_uuid:
            break
    else:
        entry = {"call_uuid": call_uuid, "started": now(), "events": [], "turns": []}
        CALLS.insert(0, entry)
        del CALLS[MAX_CALLS:]
    bucket = "turns" if kind == "transcript" else "events"
    entry[bucket].append({"at": now(), "kind": kind, **payload})
    return entry


def persist(entry: dict):
    path = DATA_DIR / f"call-{entry['call_uuid'][:8]}.json"
    path.write_text(json.dumps(entry, indent=2, default=str))
    return path


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield


app = FastAPI(title="Vobiz × Gemini Live", lifespan=lifespan)


def xml(body: str) -> Response:
    document = '<?xml version="1.0" encoding="UTF-8"?>\n' + body.strip()
    logger.info(f"Answer XML:\n{document}")
    return Response(content=document, media_type="text/xml")


@app.api_route("/answer", methods=["GET", "POST"])
async def answer(request: Request):
    """
    The XML that hands the call to the Gemini agent.

    `bidirectional="true"` is what allows this app to send playAudio back, and
    `keepCallAlive="true"` is what stops Vobiz walking on to the next element
    while the WebSocket is still open. Without the latter the stream is torn
    down immediately and the caller hears the goodbye instead of the agent.
    """
    params = await call_params(request)
    call_uuid = params.get("CallUUID", "")
    record(call_uuid, "answer", {"params": params})
    logger.info(f"Answer — call {call_uuid or '(none)'} from {params.get('From')}")

    greeting = (
        f'    <Speak voice="WOMAN" language="en-US">{xe(GREETING_XML)}</Speak>\n'
        if GREETING_XML
        else ""
    )
    return xml(f"""
<Response>
{greeting}    <Stream bidirectional="true"
            audioTrack="inbound"
            keepCallAlive="true"
            contentType="{xe(STREAM_CONTENT_TYPE)}"
            statusCallbackUrl="{xe(url('/stream-status'))}"
            statusCallbackMethod="POST">
        {ws_url('/ws')}
    </Stream>
    <Hangup/>
</Response>""")


@app.websocket("/ws")
async def stream_ws(websocket: WebSocket):
    await websocket.accept()
    logger.info("WebSocket connected from Vobiz")
    state = {"call_uuid": ""}

    def on_event(name: str, data: dict):
        call_uuid = (
            data.get("callId")
            or (data.get("start") or {}).get("callId")
            or (data.get("start") or {}).get("callUUID")
            or state["call_uuid"]
        )
        state["call_uuid"] = call_uuid or state["call_uuid"]
        record(
            state["call_uuid"],
            name,
            {k: v for k, v in data.items() if k != "media"},
        )

    def on_turn(role: str, text: str):
        if not text:
            return
        logger.info(f"[{role}] {text}")
        record(state["call_uuid"], "transcript", {"role": role, "text": text})

    session = gemini_live.new_session(websocket, on_turn=on_turn, on_event=on_event)
    try:
        while True:
            await session.handle(await websocket.receive_text())
    except WebSocketDisconnect:
        logger.info("WebSocket closed by Vobiz")
    except RuntimeError as exc:
        # When the agent hangs up itself (the end_call tool closes the socket),
        # the next receive_text() raises RuntimeError — "not connected" — rather
        # than WebSocketDisconnect. That is a normal end of call, not an error.
        logger.info(f"WebSocket already closed: {exc}")
    except Exception as exc:
        logger.error(f"WebSocket error: {type(exc).__name__}: {exc}")
    finally:
        await session.cleanup()
        for entry in CALLS:
            if entry["call_uuid"] == state["call_uuid"]:
                logger.info(f"Transcript saved to {persist(entry)}")
                break


@app.api_route("/stream-status", methods=["GET", "POST"])
async def stream_status(request: Request):
    params = await call_params(request)
    logger.info(f"stream-status {params.get('Event') or params.get('event')} {params}")
    record(params.get("CallUUID", ""), "stream-status", {"params": params})
    return JSONResponse({"ok": True})


@app.api_route("/hangup", methods=["GET", "POST"])
async def hangup(request: Request):
    params = await call_params(request)
    logger.info(
        f"Hangup — call {params.get('CallUUID')} "
        f"duration {params.get('Duration')}s cause {params.get('HangupCauseName')}"
    )
    entry = record(params.get("CallUUID", ""), "hangup", {"params": params})
    persist(entry)
    return JSONResponse({"ok": True})


@app.get("/health")
async def health():
    return {
        "public_url": BASE_URL,
        "answer_url": url("/answer"),
        "stream_ws": BASE_URL.replace("https://", "wss://") + "/ws",
        "stream_content_type": STREAM_CONTENT_TYPE,
        "gemini": gemini_live.status(),
        "calls": len(CALLS),
    }


@app.get("/calls")
async def calls(limit: int = 10):
    return CALLS[:limit]


# ---------------------------------------------------------------------------
# ngrok
# ---------------------------------------------------------------------------

def _tunnel_url() -> str | None:
    try:
        resp = requests.get("http://127.0.0.1:4040/api/tunnels", timeout=2)
        for tunnel in resp.json().get("tunnels", []):
            public = tunnel.get("public_url", "")
            if public.startswith("https://"):
                return public.rstrip("/")
    except Exception:
        return None
    return None


def start_ngrok(port: int) -> str | None:
    """Reuse a running ngrok agent, otherwise start one."""
    existing = _tunnel_url()
    if existing:
        logger.info(f"Reusing running ngrok tunnel: {existing}")
        return existing

    cmd = ["ngrok", "http", str(port), "--log=stdout"]
    if NGROK_DOMAIN:
        cmd += ["--domain", NGROK_DOMAIN]
    token = os.getenv("NGROK_AUTH_TOKEN", "").strip()
    if token:
        cmd += ["--authtoken", token]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        logger.error("ngrok is not installed — set PUBLIC_URL in .env instead")
        return None

    for _ in range(30):
        time.sleep(1)
        found = _tunnel_url()
        if found:
            logger.info(f"ngrok tunnel: {found}")
            return found
    logger.error("ngrok did not report a tunnel within 30s")
    return None


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def banner():
    cfg = gemini_live.status()
    print()
    print("=" * 78)
    print("  Vobiz XML streaming  ×  Gemini Live")
    print("=" * 78)
    print(f"  public url      {BASE_URL}")
    print(f"  answer url      {url('/answer')}     (POST)")
    print(f"  hangup url      {url('/hangup')}     (POST)")
    print(f"  stream ws       {BASE_URL.replace('https://', 'wss://')}/ws")
    print()
    print(f"  Vobiz -> app    {STREAM_CONTENT_TYPE}")
    print(f"  app -> Vobiz    {cfg['playback']}")
    print(f"  model           {cfg['model']}   voice {cfg['voice']}")
    print(f"  api key         {cfg['api_key']}")
    print()
    print("  place a call    python call.py")
    print("  read a call     curl -s localhost:%d/calls | python -m json.tool" % HTTP_PORT)
    print("=" * 78)
    print(flush=True)


def main():
    global BASE_URL
    if not BASE_URL:
        BASE_URL = start_ngrok(HTTP_PORT) or ""
    if not BASE_URL:
        raise SystemExit("No public URL. Set PUBLIC_URL in .env or install ngrok.")

    # call.py reads this so it can build the answer URL without ngrok access.
    (BASE_DIR / ".runtime.json").write_text(
        json.dumps({"public_url": BASE_URL, "port": HTTP_PORT}, indent=2)
    )
    banner()
    uvicorn.run(app, host="0.0.0.0", port=HTTP_PORT, log_level="warning")


if __name__ == "__main__":
    main()
