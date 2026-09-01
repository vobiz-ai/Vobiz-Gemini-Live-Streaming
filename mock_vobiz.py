"""
mock_vobiz.py — impersonate Vobiz and hold a whole conversation, no phone call
=============================================================================

Speaks the Vobiz stream protocol at the running server: opens the WebSocket,
sends a `start` event, streams a spoken prompt as `media` frames in real time,
collects the `playAudio` frames that come back, answers `checkpoint` with
`playedStream`, then sends `stop`.

    python mock_vobiz.py
    python mock_vobiz.py --say "What time is it in Tokyo? Keep it short."
    python mock_vobiz.py --wav question.wav --seconds 25

The reply is written to `media/reply.wav` so it can be listened to. Exits
non-zero if no audio came back, which makes it usable in CI.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import base64
import json
import os
import sys
import time
import wave
from pathlib import Path

import websockets
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")

import audio  # noqa: E402

MEDIA_DIR = BASE_DIR / "media"
MEDIA_DIR.mkdir(exist_ok=True)

STREAM_CONTENT_TYPE = os.getenv("STREAM_CONTENT_TYPE", "audio/x-l16;rate=16000")
DEFAULT_PROMPT = (
    "Hello! In one short sentence, tell me what you can help me with."
)


# ---------------------------------------------------------------------------
# The spoken prompt
# ---------------------------------------------------------------------------

def read_wav(path: Path) -> tuple[bytes, int]:
    with wave.open(str(path), "rb") as wav:
        if wav.getsampwidth() != 2 or wav.getnchannels() != 1:
            sys.exit(f"{path} must be mono 16-bit PCM WAV")
        return wav.readframes(wav.getnframes()), wav.getframerate()


def write_wav(path: Path, pcm: bytes, rate: int):
    path.write_bytes(audio.wav_header(len(pcm), rate) + pcm)


def synthesize(text: str) -> tuple[bytes, int]:
    """
    Speak the prompt with Gemini TTS so the test needs no recorded audio and no
    second provider. Cached, because the text rarely changes between runs.
    """
    from google import genai
    from google.genai import types

    # hashlib, not hash() — PYTHONHASHSEED is randomised per process, so the
    # built-in would miss the cache on every run.
    digest = hashlib.sha1(text.encode()).hexdigest()[:10]
    cache = MEDIA_DIR / f"prompt-{digest}.wav"
    if cache.exists():
        return read_wav(cache)

    key = os.getenv("GEMINI_API_KEY", "")
    if not key:
        sys.exit("GEMINI_API_KEY is required to synthesize the prompt (or pass --wav)")

    print(f"Synthesizing the prompt with Gemini TTS: {text!r}")
    client = genai.Client(api_key=key)
    response = client.models.generate_content(
        model=os.getenv("TTS_MODEL", "gemini-2.5-flash-preview-tts"),
        contents=text,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Puck")
                )
            ),
        ),
    )
    pcm = response.candidates[0].content.parts[0].inline_data.data
    write_wav(cache, pcm, 24000)   # Gemini TTS is 24 kHz PCM16 mono
    print(f"  cached {len(pcm)} bytes -> {cache.name}")
    return pcm, 24000


# ---------------------------------------------------------------------------
# The fake Vobiz side of the stream
# ---------------------------------------------------------------------------

class MockVobiz:
    def __init__(self, ws, encoding: str, rate: int):
        self.ws = ws
        self.encoding = encoding
        self.rate = rate
        # Unique per run so each mock call lands in its own data/ file, the
        # way a real CallUUID would.
        tag = f"{int(time.time()) % 100000:05d}"
        self.stream_id = f"mock-stream-{tag}"
        self.call_id = f"mock-call-{tag}"
        self.reply = bytearray()
        self.reply_rate = 0
        self.reply_content_type = ""
        self.frames = 0
        self.checkpoints: list[str] = []
        self.cleared = 0
        self.agent_hung_up = False
        self.first_audio: float | None = None
        self.started = time.monotonic()
        self.done = asyncio.Event()

    async def send(self, payload: dict):
        await self.ws.send(json.dumps(payload))

    async def start(self):
        await self.send(
            {
                "sequenceNumber": 0,
                "event": "start",
                "streamId": self.stream_id,
                "start": {
                    "callId": self.call_id,
                    "streamId": self.stream_id,
                    "accountId": "MOCK",
                    "tracks": ["inbound"],
                    "mediaFormat": {
                        "encoding": (
                            "audio/x-mulaw" if self.encoding == "mulaw" else "audio/x-l16"
                        ),
                        "sampleRate": self.rate,
                    },
                },
            }
        )
        print(f"-> start  ({self.encoding}/{self.rate})")

    async def stream_audio(self, pcm: bytes, source_rate: int):
        """Send caller audio paced in real time — the model's VAD depends on it."""
        data = audio.resample_pcm16(pcm, source_rate, self.rate)
        if self.encoding == "mulaw":
            data = audio.pcm16_to_mulaw(data)
        chunk = audio.frame_bytes(self.encoding, self.rate, 20)
        for i in range(0, len(data), chunk):
            await self.send(
                {
                    "event": "media",
                    "sequenceNumber": self.frames + 1,
                    "streamId": self.stream_id,
                    "media": {
                        "track": "inbound",
                        "chunk": self.frames + 1,
                        "timestamp": str(self.frames * 20),
                        "payload": base64.b64encode(data[i:i + chunk]).decode(),
                    },
                }
            )
            self.frames += 1
            await asyncio.sleep(0.02)

    async def silence(self, seconds: float):
        samples = int(self.rate * seconds)
        quiet = b"\x00" * (samples * (1 if self.encoding == "mulaw" else 2))
        if self.encoding == "mulaw":
            quiet = bytes([0xFF]) * samples   # mu-law silence is 0xFF, not 0x00
            await self.stream_raw(quiet)
        else:
            await self.stream_raw(quiet)

    async def stream_raw(self, data: bytes):
        chunk = audio.frame_bytes(self.encoding, self.rate, 20)
        for i in range(0, len(data), chunk):
            await self.send(
                {
                    "event": "media",
                    "sequenceNumber": self.frames + 1,
                    "streamId": self.stream_id,
                    "media": {
                        "track": "inbound",
                        "chunk": self.frames + 1,
                        "timestamp": str(self.frames * 20),
                        "payload": base64.b64encode(data[i:i + chunk]).decode(),
                    },
                }
            )
            self.frames += 1
            await asyncio.sleep(0.02)

    async def reader(self):
        try:
            await self._read_loop()
        except websockets.ConnectionClosed:
            self.agent_hung_up = True

    async def _read_loop(self):
        async for message in self.ws:
            data = json.loads(message)
            event = data.get("event")

            if event == "playAudio":
                media = data.get("media", {})
                payload = base64.b64decode(media.get("payload", ""))
                if self.first_audio is None:
                    self.first_audio = time.monotonic() - self.started
                    print(
                        f"<- playAudio  first frame after "
                        f"{self.first_audio:.2f}s  "
                        f"({media.get('contentType')} @ {media.get('sampleRate')})"
                    )
                self.reply_rate = int(media.get("sampleRate") or 0)
                self.reply_content_type = media.get("contentType") or ""
                self.reply += payload

            elif event == "checkpoint":
                name = data.get("name", "")
                self.checkpoints.append(name)
                print(f"<- checkpoint {name}  ({len(self.reply)} bytes queued)")
                # Vobiz confirms a checkpoint once the queued audio has played.
                await self.send(
                    {
                        "event": "playedStream",
                        "streamId": self.stream_id,
                        "name": name,
                    }
                )

            elif event == "clearAudio":
                self.cleared += 1
                print("<- clearAudio (barge-in)")
                await self.send(
                    {"event": "clearedAudio", "streamId": self.stream_id}
                )

            else:
                print(f"<- {event}: {json.dumps(data)[:160]}")

    async def stop(self):
        await self.send(
            {
                "event": "stop",
                "streamId": self.stream_id,
                "stop": {"callId": self.call_id, "reason": "mock test finished"},
            }
        )
        print("-> stop")


async def run(args) -> int:
    encoding, rate = audio.parse_content_type(STREAM_CONTENT_TYPE)

    if args.wav:
        pcm, source_rate = read_wav(Path(args.wav))
    else:
        pcm, source_rate = synthesize(args.say)

    print(f"Connecting to {args.ws}")
    async with websockets.connect(args.ws, max_size=None) as ws:
        mock = MockVobiz(ws, encoding, rate)
        reader = asyncio.create_task(mock.reader())

        try:
            await mock.start()

            # Let the greeting play before talking over it.
            await mock.silence(args.greeting_wait)
            print(f"-> media  {len(pcm)} bytes of speech @ {source_rate} Hz")
            await mock.stream_audio(pcm, source_rate)

            # Keep the stream open with silence so the model's VAD sees the end
            # of the turn and the reply has time to arrive.
            remaining = max(0.0, args.seconds - (time.monotonic() - mock.started))
            await mock.silence(remaining)

            await mock.stop()
        except websockets.ConnectionClosed:
            # The agent called end_call and the server closed the stream. On a
            # real call that is what makes Vobiz move on to <Hangup/>.
            mock.agent_hung_up = True
            print("<- stream closed by the agent (end_call)")

        await asyncio.sleep(0.5)
        reader.cancel()

    # The reply arrives in whatever playAudio declared. A mu-law payload has to
    # be expanded back to PCM before it can be written as a playable WAV.
    rate_out = mock.reply_rate or 24000
    reply = bytes(mock.reply)
    reply_encoding, _ = audio.parse_content_type(mock.reply_content_type)
    if reply_encoding == "mulaw":
        reply = audio.mulaw_to_pcm16(reply)
    seconds = len(reply) / (rate_out * 2)
    print()
    print(f"  media frames sent      {mock.frames}")
    print(f"  reply bytes received   {len(mock.reply)} of {reply_encoding}"
          f"/{rate_out}  ({seconds:.1f}s)")
    print(f"  checkpoints            {len(mock.checkpoints)} {mock.checkpoints}")
    print(f"  barge-ins (clearAudio) {mock.cleared}")
    print(f"  agent hung up          {'yes (end_call)' if mock.agent_hung_up else 'no'}")
    if mock.first_audio is not None:
        print(f"  first audio            {mock.first_audio:.2f}s after start")

    if reply:
        out = MEDIA_DIR / "reply.wav"
        write_wav(out, reply, rate_out)
        print(f"  reply audio            {out}")
        print("\nPASS — the bridge carried audio in both directions.")
        return 0

    print("\nFAIL — no playAudio came back. Check the server log.")
    return 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--ws",
        default=f"ws://127.0.0.1:{os.getenv('HTTP_PORT', '8000')}/ws",
        help="the server's stream endpoint",
    )
    parser.add_argument("--say", default=DEFAULT_PROMPT, help="prompt to speak")
    parser.add_argument("--wav", default="", help="mono 16-bit WAV to send instead")
    parser.add_argument(
        "--seconds", type=float, default=22.0, help="total length of the mock call"
    )
    parser.add_argument(
        "--greeting-wait",
        type=float,
        default=6.0,
        help="silence before speaking, so the greeting finishes first",
    )
    raise SystemExit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
