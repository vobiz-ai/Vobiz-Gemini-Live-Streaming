"""
gemini_live.py — bridge a Vobiz bidirectional <Stream> to the Gemini Live API
============================================================================

One phone call, two WebSockets:

    caller  <--PSTN-->  Vobiz  <--ws-->  this process  <--ws-->  Gemini Live

The Vobiz side speaks JSON text frames (`start`, `media`, `dtmf`,
`playedStream`, `clearedAudio`, `stop`) and is fed with `playAudio`,
`checkpoint` and `clearAudio`. The Gemini side speaks the google-genai Live
protocol and does STT, the LLM and TTS in one session, with its own voice
activity detection.

Default formats line up so that no audio is converted in either direction:

    Vobiz -> app   L16 mono 16 kHz   == Gemini Live realtime input
    app -> Vobiz   L16 mono 24 kHz   == Gemini Live audio output

Barge-in: Gemini's VAD reports `server_content.interrupted` the moment the
caller talks over the agent. That is forwarded to Vobiz as `clearAudio`, which
drops whatever playback is still queued on the call leg. Without it the caller
keeps hearing a reply the model has already abandoned.
"""

from __future__ import annotations

import array
import asyncio
import base64
import collections
import json
import logging
import math
import os
import time

from google import genai
from google.genai import types

import audio

logger = logging.getLogger("gemini")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-live")
GEMINI_VOICE = os.getenv("GEMINI_VOICE", "Aoede")
GEMINI_LANGUAGE = os.getenv("GEMINI_LANGUAGE", "").strip()

SYSTEM_PROMPT = os.getenv(
    "AGENT_SYSTEM_PROMPT",
    "You are a voice assistant on a live telephone call. Keep every reply to "
    "one or two short sentences. Speak plainly, never use markdown or emoji, "
    "and read numbers digit by digit. If the caller says goodbye, say goodbye "
    "and call the end_call function.",
)
GREETING = os.getenv(
    "AGENT_GREETING",
    "Hi, you are through to the Gemini voice agent. How can I help?",
)

# What we send back to Vobiz. 24 kHz is Gemini's native output rate, and Vobiz
# accepts L16 at 24 kHz on playAudio even though <Stream> may not be configured
# for it — the two directions are independent.
OUTPUT_CONTENT_TYPE = os.getenv("OUTPUT_CONTENT_TYPE", "audio/x-l16")
OUTPUT_SAMPLE_RATE = int(os.getenv("OUTPUT_SAMPLE_RATE", "24000"))
PLAY_CHUNK_MS = int(os.getenv("PLAY_CHUNK_MS", "20"))

VAD_SILENCE_MS = os.getenv("VAD_SILENCE_MS", "").strip()
VAD_PREFIX_PADDING_MS = os.getenv("VAD_PREFIX_PADDING_MS", "").strip()
# LOW makes background noise far less likely to count as the caller speaking
# (and so interrupting the agent). Empty = the API default (HIGH).
VAD_START_SENSITIVITY = os.getenv("VAD_START_SENSITIVITY", "").strip().upper()
VAD_END_SENSITIVITY = os.getenv("VAD_END_SENSITIVITY", "").strip().upper()
# Lets the model decide not to answer audio that isn't meant for it.
PROACTIVE_AUDIO = os.getenv("PROACTIVE_AUDIO", "false").lower() == "true"

# Noise gate: only audio clearly louder than the line's background reaches
# Gemini; everything else is sent as silence. The caller is close to the phone,
# while background talk, TV and clatter are quieter, so loudness separates them
# where Gemini's own VAD (which reacts to any speech) cannot.
NOISE_GATE = os.getenv("NOISE_GATE", "false").lower() == "true"
NOISE_GATE_RATIO = float(os.getenv("NOISE_GATE_RATIO", "2.5"))     # x background level
NOISE_GATE_MIN_RMS = float(os.getenv("NOISE_GATE_MIN_RMS", "250"))  # int16 RMS floor
NOISE_GATE_HOLD_MS = int(os.getenv("NOISE_GATE_HOLD_MS", "400"))    # stay open after speech
NOISE_GATE_PREROLL_MS = int(os.getenv("NOISE_GATE_PREROLL_MS", "200"))  # keep word onsets
NOISE_GATE_ATTACK_MS = int(os.getenv("NOISE_GATE_ATTACK_MS", "60"))   # loud this long to open (skips clicks, clinks)


class NoiseGate:
    """Per-call gate on 16-bit mono PCM frames, tracking the background level."""

    def __init__(self):
        self.levels: collections.deque[float] = collections.deque(maxlen=250)  # last ~5 s, every frame
        self.preroll: collections.deque[bytes] = collections.deque()
        self.preroll_bytes = 0
        self.hold_ms = 0.0  # audio time the gate stays open for
        self.loud_ms = 0.0  # how long the signal has been loud while the gate is closed
        self.frames = self.passed = 0

    def threshold(self) -> float:
        return max(NOISE_GATE_MIN_RMS, self.floor() * NOISE_GATE_RATIO)

    def floor(self) -> float:
        """Background level: the quietest fifth of recent frames (the gaps between words)."""
        if len(self.levels) < 10:
            return 0.0
        ordered = sorted(self.levels)
        return ordered[len(ordered) // 5]

    def process(self, pcm: bytes, rate: int) -> list[bytes]:
        """Returns the frames to send: real audio while open, silence while closed."""
        self.frames += 1
        a = array.array("h", pcm)
        rms = math.sqrt(sum(x * x for x in a) / max(len(a), 1))
        frame_ms = 1000 * len(pcm) / (2 * rate)
        loud = rms > self.threshold()
        self.levels.append(rms)
        self.loud_ms = self.loud_ms + frame_ms if loud else 0.0
        if loud and (self.hold_ms > 0 or self.loud_ms >= NOISE_GATE_ATTACK_MS):
            self.hold_ms = NOISE_GATE_HOLD_MS
        if self.hold_ms > 0:
            self.hold_ms -= frame_ms
            out = list(self.preroll) + [pcm]
            self.preroll.clear(); self.preroll_bytes = 0
            self.passed += 1
            return out
        self.preroll.append(pcm); self.preroll_bytes += len(pcm)
        limit = rate * 2 * NOISE_GATE_PREROLL_MS // 1000
        while self.preroll_bytes > limit:
            self.preroll_bytes -= len(self.preroll.popleft())
        return [bytes(len(pcm))]

    def summary(self) -> str:
        pct = 100 * self.passed / max(self.frames, 1)
        return f"noise gate passed {pct:.0f}% of frames, background RMS {self.floor():.0f}, threshold {self.threshold():.0f}"

ENABLE_END_CALL = os.getenv("ENABLE_END_CALL", "true").lower() == "true"

END_CALL_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="end_call",
            description=(
                "Hang up the telephone call. Call this only after saying "
                "goodbye, when the conversation is finished or the caller asks "
                "to end the call."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "reason": types.Schema(
                        type=types.Type.STRING,
                        description="Short reason the call is ending.",
                    )
                },
            ),
        )
    ]
)


def status() -> dict:
    """Configuration summary, for the banner and /health."""
    out_encoding, _ = audio.parse_content_type(OUTPUT_CONTENT_TYPE)
    return {
        "model": GEMINI_MODEL,
        "voice": GEMINI_VOICE,
        "language": GEMINI_LANGUAGE or "auto",
        "api_key": "set" if GEMINI_API_KEY else "MISSING",
        "playback": f"{out_encoding}/{OUTPUT_SAMPLE_RATE} in {PLAY_CHUNK_MS}ms frames",
        "end_call_tool": ENABLE_END_CALL,
        "vad": {
            "start_sensitivity": VAD_START_SENSITIVITY or "default",
            "end_sensitivity": VAD_END_SENSITIVITY or "default",
            "prefix_padding_ms": VAD_PREFIX_PADDING_MS or "default",
            "silence_ms": VAD_SILENCE_MS or "default",
        },
        "proactive_audio": PROACTIVE_AUDIO,
        "noise_gate": f"on, {NOISE_GATE_RATIO}x background, min RMS {NOISE_GATE_MIN_RMS:.0f}" if NOISE_GATE else "off",
    }


def live_config() -> types.LiveConnectConfig:
    speech = types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=GEMINI_VOICE)
        ),
    )
    if GEMINI_LANGUAGE:
        speech.language_code = GEMINI_LANGUAGE

    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        speech_config=speech,
        system_instruction=types.Content(
            role="user", parts=[types.Part(text=SYSTEM_PROMPT)]
        ),
        # Both transcriptions are what makes the call readable afterwards; the
        # audio itself is never stored by this bridge.
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )

    if VAD_SILENCE_MS or VAD_PREFIX_PADDING_MS or VAD_START_SENSITIVITY or VAD_END_SENSITIVITY:
        detection = types.AutomaticActivityDetection()
        if VAD_SILENCE_MS:
            detection.silence_duration_ms = int(VAD_SILENCE_MS)
        if VAD_PREFIX_PADDING_MS:
            detection.prefix_padding_ms = int(VAD_PREFIX_PADDING_MS)
        if VAD_START_SENSITIVITY:
            detection.start_of_speech_sensitivity = getattr(
                types.StartSensitivity, f"START_SENSITIVITY_{VAD_START_SENSITIVITY}")
        if VAD_END_SENSITIVITY:
            detection.end_of_speech_sensitivity = getattr(
                types.EndSensitivity, f"END_SENSITIVITY_{VAD_END_SENSITIVITY}")
        config.realtime_input_config = types.RealtimeInputConfig(
            automatic_activity_detection=detection
        )

    if PROACTIVE_AUDIO:
        config.proactivity = types.ProactivityConfig(proactive_audio=True)

    if ENABLE_END_CALL:
        config.tools = [END_CALL_TOOL]
    return config


# ===========================================================================
#  The Vobiz half of the call
# ===========================================================================

class VobizStream:
    """`playAudio` / `checkpoint` / `clearAudio` out, media frames in."""

    def __init__(self, ws):
        self.ws = ws
        self.stream_id: str | None = None
        self.call_id: str | None = None
        # Format Vobiz is sending us, read from start.mediaFormat — never
        # assumed, because the <Stream contentType> can be changed in the XML
        # without touching this code.
        self.in_encoding = "l16"
        self.in_rate = 16000
        self.out_encoding, _ = audio.parse_content_type(OUTPUT_CONTENT_TYPE)
        self.out_rate = OUTPUT_SAMPLE_RATE
        self.chunk = audio.frame_bytes(self.out_encoding, self.out_rate, PLAY_CHUNK_MS)
        self.checkpoints = 0
        self.played_bytes = 0

    async def send(self, payload: dict):
        data = json.dumps(payload)
        if hasattr(self.ws, "send_text"):
            await self.ws.send_text(data)   # Starlette / FastAPI
        else:
            await self.ws.send(data)        # websockets library

    def read_start(self, data: dict) -> tuple[str | None, str | None]:
        start = data.get("start", {}) or {}
        self.stream_id = data.get("streamId") or start.get("streamId")
        self.call_id = (
            data.get("callId")
            or start.get("callId")
            or start.get("callUUID")
            or data.get("CallUUID")
        )
        fmt = start.get("mediaFormat") or {}
        encoding = fmt.get("encoding") or ""
        if encoding:
            self.in_encoding, _ = audio.parse_content_type(encoding)
        rate = fmt.get("sampleRate")
        if rate:
            self.in_rate = int(rate)
        return self.stream_id, self.call_id

    async def play(self, pcm24: bytes):
        """Gemini audio -> `playAudio` frames on the call leg."""
        if not pcm24:
            return
        data = audio.from_gemini(pcm24, self.out_encoding, self.out_rate)
        self.played_bytes += len(data)
        for i in range(0, len(data), self.chunk):
            frame = {
                "event": "playAudio",
                "media": {
                    "contentType": OUTPUT_CONTENT_TYPE,
                    "sampleRate": self.out_rate,
                    "payload": base64.b64encode(data[i:i + self.chunk]).decode(),
                },
            }
            if self.stream_id:
                frame["streamId"] = self.stream_id
            await self.send(frame)

    async def checkpoint(self, name: str = "") -> str:
        """Ask Vobiz to confirm when everything queued so far has played."""
        self.checkpoints += 1
        label = name or f"turn-{self.checkpoints}"
        if self.stream_id:
            await self.send(
                {"event": "checkpoint", "streamId": self.stream_id, "name": label}
            )
        return label

    async def clear(self):
        """Barge-in — drop whatever Vobiz still has queued for playback."""
        if self.stream_id:
            await self.send({"event": "clearAudio", "streamId": self.stream_id})

    async def close(self):
        try:
            await self.ws.close()
        except Exception:
            pass


# ===========================================================================
#  The bridge
# ===========================================================================

class GeminiLiveSession:
    """
    Owns one Gemini Live session for the lifetime of one Vobiz WebSocket.

    `handle()` is called with each text frame Vobiz sends. Everything from
    Gemini arrives on a reader task, because the two sides are independent —
    the caller can start talking while the model is still speaking.
    """

    def __init__(self, ws, on_turn=None, on_event=None):
        self.vobiz = VobizStream(ws)
        self.on_turn = on_turn or (lambda role, text: None)
        self.on_event = on_event or (lambda name, data: None)

        self.client = genai.Client(api_key=GEMINI_API_KEY, http_options={"api_version": "v1beta"})
        self.session = None
        self.ready = asyncio.Event()
        self.runner: asyncio.Task | None = None
        self.closed = False

        # Audio arriving from Vobiz before Gemini finishes its handshake would
        # otherwise be dropped, and the caller's first words are usually the
        # important ones.
        self.inbound: asyncio.Queue[bytes] = asyncio.Queue(maxsize=400)
        self.pump: asyncio.Task | None = None

        self.said: list[str] = []
        self.heard: list[str] = []
        self.hangup_after_playback = False
        self.frames_in = 0
        self.gate = NoiseGate() if NOISE_GATE else None

    # -- Vobiz -> here ------------------------------------------------------

    async def handle(self, message: str):
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            logger.warning("Non-JSON frame from Vobiz")
            return

        event = data.get("event")

        if event == "start":
            stream_id, call_id = self.vobiz.read_start(data)
            logger.info(
                f"start — call {call_id} stream {stream_id} "
                f"in {self.vobiz.in_encoding}/{self.vobiz.in_rate}"
            )
            self.on_event("stream:start", data)
            await self.connect()

        elif event == "media":
            payload = (data.get("media") or {}).get("payload")
            if not payload:
                return
            self.frames_in += 1
            pcm = audio.to_gemini(
                base64.b64decode(payload), self.vobiz.in_encoding, self.vobiz.in_rate
            )
            frames = self.gate.process(pcm, audio.GEMINI_INPUT_RATE) if self.gate else [pcm]
            for frame in frames:
                try:
                    self.inbound.put_nowait(frame)
                except asyncio.QueueFull:
                    # Better to drop the oldest audio than to let the queue grow
                    # into a permanent delay behind the live conversation.
                    try:
                        self.inbound.get_nowait()
                        self.inbound.put_nowait(frame)
                    except asyncio.QueueEmpty:
                        pass

        elif event == "dtmf":
            digit = (data.get("dtmf") or {}).get("digit", "")
            logger.info(f"dtmf {digit}")
            self.on_event("stream:dtmf", data)
            if digit and self.session:
                await self.session.send_realtime_input(
                    text=f"The caller pressed the keypad digit {digit}."
                )

        elif event == "playedStream":
            self.on_event("stream:playedStream", data)
            if self.hangup_after_playback:
                logger.info("Goodbye played — closing the stream")
                await self.vobiz.close()

        elif event == "clearedAudio":
            self.on_event("stream:clearedAudio", data)

        elif event == "stop":
            logger.info(f"stop — {self.frames_in} media frames received")
            self.on_event("stream:stop", data)
            await self.cleanup()

        else:
            self.on_event(f"stream:{event or 'unknown'}", data)

    # -- Gemini ------------------------------------------------------------

    async def connect(self):
        if self.runner:
            return
        if not GEMINI_API_KEY:
            logger.error("GEMINI_API_KEY is not set — no agent on this call")
            return
        self.runner = asyncio.create_task(self._run())
        self.pump = asyncio.create_task(self._pump_audio())

    async def _run(self):
        try:
            async with self.client.aio.live.connect(
                model=GEMINI_MODEL, config=live_config()
            ) as session:
                self.session = session
                self.ready.set()
                logger.info(f"Gemini Live connected — {GEMINI_MODEL}")
                self.on_event("gemini:connected", {"model": GEMINI_MODEL})

                if GREETING:
                    # A client-content turn makes the model speak first; the
                    # caller should never have to open the conversation.
                    await session.send_client_content(
                        turns=types.Content(
                            role="user",
                            parts=[types.Part(
                                text=f"Greet the caller with exactly: {GREETING}"
                            )],
                        ),
                        turn_complete=True,
                    )

                # `session.receive()` is documented as yielding *one turn* — it
                # stops at turn_complete. Leaving it as a bare `async for` exits
                # the `async with`, which closes the Gemini socket the moment the
                # greeting finishes, and every later media frame fails with
                # "sent 1000 (OK)". The outer loop is what keeps the call alive.
                while not self.closed:
                    async for message in session.receive():
                        await self._on_message(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"Gemini session ended: {type(exc).__name__}: {exc}")
            self.on_event("gemini:error", {"error": f"{type(exc).__name__}: {exc}"})
        finally:
            self.ready.set()  # never leave the pump waiting on a dead session
            self.session = None

    async def _pump_audio(self):
        """Caller audio -> Gemini, once the handshake is done."""
        await self.ready.wait()
        while not self.closed:
            pcm = await self.inbound.get()
            if not self.session:
                continue
            try:
                await self.session.send_realtime_input(
                    audio=types.Blob(
                        data=pcm, mime_type=f"audio/pcm;rate={audio.GEMINI_INPUT_RATE}"
                    )
                )
            except Exception as exc:
                logger.error(f"send_realtime_input failed: {exc}")
                return

    async def _on_message(self, message):
        content = getattr(message, "server_content", None)

        if getattr(message, "data", None):
            await self.vobiz.play(message.data)

        if content:
            if getattr(content, "interrupted", None):
                logger.info("Barge-in — clearing queued playback")
                await self.vobiz.clear()
                self.on_event("gemini:interrupted", {})

            transcript = getattr(content, "input_transcription", None)
            if transcript and transcript.text:
                self.heard.append(transcript.text)

            transcript = getattr(content, "output_transcription", None)
            if transcript and transcript.text:
                self.said.append(transcript.text)

            if getattr(content, "turn_complete", None):
                self._flush_turns()
                await self.vobiz.checkpoint()

        tool_call = getattr(message, "tool_call", None)
        if tool_call and tool_call.function_calls:
            await self._on_tool_call(tool_call.function_calls)

        go_away = getattr(message, "go_away", None)
        if go_away:
            logger.warning(f"Gemini go_away — {go_away.time_left} left in session")
            self.on_event("gemini:go_away", {"time_left": str(go_away.time_left)})

    def _flush_turns(self):
        if self.heard:
            self.on_turn("caller", "".join(self.heard).strip())
            self.heard = []
        if self.said:
            self.on_turn("agent", "".join(self.said).strip())
            self.said = []

    async def _on_tool_call(self, calls):
        responses = []
        for call in calls:
            logger.info(f"tool call {call.name}({call.args})")
            self.on_event("gemini:tool_call", {"name": call.name, "args": call.args})
            if call.name == "end_call":
                # The audio for the goodbye is still queued on the call leg, so
                # the hangup waits for the checkpoint to come back as
                # playedStream rather than cutting the caller off mid-word.
                self.hangup_after_playback = True
            responses.append(
                types.FunctionResponse(
                    id=call.id, name=call.name, response={"result": "ok"}
                )
            )
        if self.session and responses:
            await self.session.send_tool_response(function_responses=responses)

    # -- Teardown ----------------------------------------------------------

    async def cleanup(self):
        if self.closed:
            return
        self.closed = True
        self._flush_turns()
        for task in (self.pump, self.runner):
            if task:
                task.cancel()
        for task in (self.pump, self.runner):
            if task:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        if self.gate:
            logger.info(self.gate.summary())
        logger.info(
            f"session closed — {self.frames_in} frames in, "
            f"{self.vobiz.played_bytes} bytes played, "
            f"{self.vobiz.checkpoints} checkpoints"
        )


def new_session(ws, on_turn=None, on_event=None) -> GeminiLiveSession:
    return GeminiLiveSession(ws, on_turn=on_turn, on_event=on_event)
