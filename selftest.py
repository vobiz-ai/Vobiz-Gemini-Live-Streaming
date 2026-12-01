"""
selftest.py — check everything that can be checked without a phone call
=======================================================================

    python selftest.py             # offline: XML, audio maths, configuration
    python selftest.py --gemini    # also open a real Gemini Live session

Run this before every live call. Malformed answer XML is not an HTTP error —
Vobiz accepts the response, then drops the call about a second later and the
only trace is the CDR field `hangup_cause_name: "Invalid Answer XML"`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")

# A public URL must exist before app.py is imported, or the XML has no host in
# it. This is only for the test — it never places a call.
# `load_dotenv` above has already put an empty PUBLIC_URL in the environment
# when .env leaves it blank for ngrok, so setdefault would not fire.
if not os.environ.get("PUBLIC_URL"):
    os.environ["PUBLIC_URL"] = "https://selftest.example.ngrok.app"

import audio      # noqa: E402
import gemini_live  # noqa: E402

PASSED = 0
FAILED = 0
SKIPPED = 0

# CI runs the offline half of this file with no credentials at all, so the
# checks that need an API key report as skipped rather than failing the build.
HAS_KEY = bool(os.getenv("GEMINI_API_KEY", "").strip())


def check(name: str, condition: bool, detail: str = ""):
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  ok    {name}" + (f"  — {detail}" if detail else ""))
    else:
        FAILED += 1
        print(f"  FAIL  {name}" + (f"  — {detail}" if detail else ""))


def skip(name: str, why: str):
    global SKIPPED
    SKIPPED += 1
    print(f"  skip  {name}  — {why}")


# ---------------------------------------------------------------------------

def test_audio():
    print("\naudio conversion")

    pcm = b"".join(
        int(20000 * __import__("math").sin(i / 8)).to_bytes(2, "little", signed=True)
        for i in range(1600)
    )

    roundtrip = audio.mulaw_to_pcm16(audio.pcm16_to_mulaw(pcm))
    check("mu-law round trip keeps the length", len(roundtrip) == len(pcm))
    error = max(
        abs(int.from_bytes(pcm[i:i + 2], "little", signed=True)
            - int.from_bytes(roundtrip[i:i + 2], "little", signed=True))
        for i in range(0, len(pcm), 2)
    )
    # mu-law is logarithmic: the quantisation step grows with amplitude, so the
    # bound has to be relative. 5% of full scale is well inside G.711 spec.
    check("mu-law error within a quantisation step", error < 20000 * 0.05,
          f"max {error} on a 20000 amplitude tone")

    up = audio.resample_pcm16(pcm, 8000, 16000)
    check("8k -> 16k doubles the samples", abs(len(up) - len(pcm) * 2) <= 4,
          f"{len(pcm)} -> {len(up)} bytes")
    down = audio.resample_pcm16(pcm, 24000, 8000)
    check("24k -> 8k thirds the samples", abs(len(down) - len(pcm) // 3) <= 4,
          f"{len(pcm)} -> {len(down)} bytes")
    check("same rate is a no-op", audio.resample_pcm16(pcm, 16000, 16000) is pcm)
    check("empty input is safe", audio.resample_pcm16(b"", 8000, 16000) == b"")

    # The byte counts published in the Vobiz playAudio documentation.
    check("20ms of mu-law/8000 is 160 bytes", audio.frame_bytes("mulaw", 8000, 20) == 160)
    check("20ms of L16/8000 is 320 bytes", audio.frame_bytes("l16", 8000, 20) == 320)
    check("20ms of L16/16000 is 640 bytes", audio.frame_bytes("l16", 16000, 20) == 640)
    check("20ms of L16/24000 is 960 bytes", audio.frame_bytes("l16", 24000, 20) == 960)

    check("parse audio/x-l16;rate=16000",
          audio.parse_content_type("audio/x-l16;rate=16000") == ("l16", 16000))
    check("parse audio/x-mulaw;rate=8000",
          audio.parse_content_type("audio/x-mulaw;rate=8000") == ("mulaw", 8000))
    check("parse a bare encoding from start.mediaFormat",
          audio.parse_content_type("audio/x-l16")[0] == "l16")

    # 16 kHz in and 24 kHz out is the whole point: no conversion either way.
    check("L16/16000 reaches Gemini untouched",
          audio.to_gemini(pcm, "l16", 16000) is pcm)
    check("Gemini 24 kHz reaches Vobiz untouched",
          audio.from_gemini(pcm, "l16", 24000) is pcm)
    check("mu-law/8000 caller audio is upsampled to 16k",
          len(audio.to_gemini(audio.pcm16_to_mulaw(pcm), "mulaw", 8000))
          == len(pcm) * 2)


def test_xml():
    print("\nanswer XML")
    from fastapi.testclient import TestClient
    import app as server

    with TestClient(server.app) as client:
        response = client.post("/answer", data={"CallUUID": "test-uuid", "From": "+910"})

    check("HTTP 200", response.status_code == 200, f"got {response.status_code}")
    check("content type is XML", "xml" in response.headers.get("content-type", ""))

    body = response.text
    try:
        root = ET.fromstring(body)
        check("document is well-formed XML", True)
    except ET.ParseError as exc:
        check("document is well-formed XML", False, str(exc))
        print(body)
        return

    check("root element is <Response>", root.tag == "Response")
    stream = root.find("Stream")
    check("<Stream> is present", stream is not None)
    if stream is None:
        return

    attrs = stream.attrib
    check("bidirectional=true", attrs.get("bidirectional") == "true")
    check("keepCallAlive=true", attrs.get("keepCallAlive") == "true",
          "without it Vobiz walks past <Stream> and the socket is torn down")
    check("audioTrack=inbound", attrs.get("audioTrack") == "inbound")
    check("statusCallbackUrl is set", bool(attrs.get("statusCallbackUrl")))

    content_type = attrs.get("contentType", "")
    encoding, rate = audio.parse_content_type(content_type)
    check("contentType parses", bool(content_type), content_type)
    check("inbound rate is 8000 or 16000", rate in (8000, 16000),
          "inbound L16/24000 parses but never delivers a usable stream")

    target = (stream.text or "").strip()
    check("<Stream> body is a wss:// URL", target.startswith("wss://"), target)
    check("no unescaped ampersand in the document", " & " not in body)
    check("<Hangup/> follows the stream", root.find("Hangup") is not None)

    print("\n" + body)


def test_config():
    print("\nconfiguration")
    cfg = gemini_live.status()
    if HAS_KEY:
        check("GEMINI_API_KEY is set", cfg["api_key"] == "set")
    else:
        skip("GEMINI_API_KEY is set", "no key in the environment")
    check("a model is configured", bool(cfg["model"]), cfg["model"])

    out_encoding, out_rate = audio.parse_content_type(gemini_live.OUTPUT_CONTENT_TYPE)
    check("playback rate is one Vobiz accepts", out_rate in (8000, 16000, 24000),
          f"{out_encoding}/{out_rate}")
    check("playback frame is a whole number of samples",
          gemini_live.PLAY_CHUNK_MS in range(10, 61),
          f"{gemini_live.PLAY_CHUNK_MS}ms — the docs ask for 20–60ms")

    config = gemini_live.live_config()
    check("response modality is AUDIO",
          any("AUDIO" in str(m) for m in config.response_modalities))
    check("input transcription is on", config.input_audio_transcription is not None)
    check("output transcription is on", config.output_audio_transcription is not None)
    check("a voice is selected",
          bool(config.speech_config.voice_config.prebuilt_voice_config.voice_name),
          gemini_live.GEMINI_VOICE)


def test_noise_gate():
    print("\nnoise gate and VAD settings")
    import array, math, random
    rng = random.Random(1)

    def frame(amp):
        return array.array("h", [int(amp * math.sin(2 * math.pi * 300 * i / 16000) + rng.gauss(0, amp * 0.2))
                                 for i in range(320)]).tobytes()

    def passed(gate, amp, n):
        return sum(any(any(f) for f in gate.process(frame(amp), 16000)) for _ in range(n))

    g = gemini_live.NoiseGate()
    passed(g, 400, 150)                       # learn a café-level background
    check("background chatter is blocked once learned", passed(g, 400, 50) == 0)
    check("a short clink does not open the gate", passed(g, 3000, 2) == 0)
    passed(g, 400, 30)
    check("the caller at the phone gets through", passed(g, 4000, 60) >= 55)
    q = gemini_live.NoiseGate()
    passed(q, 60, 150)
    check("a soft caller in a quiet room gets through", passed(q, 1200, 60) >= 55)
    out = gemini_live.NoiseGate().process(frame(10), 16000)
    check("a closed gate sends silence of the same length",
          len(out) == 1 and len(out[0]) == 640 and not any(out[0]))

    config = gemini_live.live_config()
    if gemini_live.VAD_START_SENSITIVITY:
        det = config.realtime_input_config.automatic_activity_detection
        check("VAD start sensitivity is applied", det.start_of_speech_sensitivity is not None,
              gemini_live.VAD_START_SENSITIVITY)
    if gemini_live.PROACTIVE_AUDIO:
        check("proactive audio is applied", bool(config.proactivity and config.proactivity.proactive_audio))


async def test_gemini_live():
    print("\nGemini Live session (real API call)")
    if not gemini_live.GEMINI_API_KEY:
        check("GEMINI_API_KEY is set", False)
        return

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=gemini_live.GEMINI_API_KEY, http_options={"api_version": "v1beta"})
    audio_bytes = 0
    text = []
    try:
        async with client.aio.live.connect(
            model=gemini_live.GEMINI_MODEL, config=gemini_live.live_config()
        ) as session:
            check("session opened", True, gemini_live.GEMINI_MODEL)
            await session.send_client_content(
                turns=types.Content(
                    role="user",
                    parts=[types.Part(text="Say exactly: streaming works.")],
                ),
                turn_complete=True,
            )
            # One 20 ms frame of silence proves the realtime input path accepts
            # the same blob the bridge sends on every media frame.
            await session.send_realtime_input(
                audio=types.Blob(data=b"\x00" * 640, mime_type="audio/pcm;rate=16000")
            )

            async def drain():
                async for message in session.receive():
                    if getattr(message, "data", None):
                        audio_bytes_local[0] += len(message.data)
                    content = getattr(message, "server_content", None)
                    if content:
                        out = getattr(content, "output_transcription", None)
                        if out and out.text:
                            text.append(out.text)
                        if getattr(content, "turn_complete", None):
                            return

            audio_bytes_local = [0]
            await asyncio.wait_for(drain(), timeout=45)
            audio_bytes = audio_bytes_local[0]
    except Exception as exc:
        check("session opened", False, f"{type(exc).__name__}: {exc}")
        return

    check("audio came back", audio_bytes > 0, f"{audio_bytes} bytes of 24 kHz PCM")
    check("output transcription came back", bool(text), "".join(text).strip())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--gemini", action="store_true", help="also open a real Gemini Live session"
    )
    args = parser.parse_args()

    print("=" * 72)
    print("  Vobiz × Gemini Live — selftest")
    print("=" * 72)

    test_audio()
    test_config()
    test_noise_gate()
    test_xml()
    if args.gemini:
        if HAS_KEY:
            asyncio.run(test_gemini_live())
        else:
            print("\nGemini Live session (real API call)")
            skip("live session", "GEMINI_API_KEY is not set")

    print()
    print("=" * 72)
    summary = f"  {PASSED} passed, {FAILED} failed"
    if SKIPPED:
        summary += f", {SKIPPED} skipped"
    print(summary)
    print("=" * 72)
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    main()
