"""
make_noise_test.py — a repeatable "caller in a busy cafe" recording
====================================================================

Builds a 32 s, 16 kHz mono WAV: chatter from other tables, crockery clinks and
room noise all the way through, with the caller's question at 7 s and their
goodbye at 23 s, about 8.5 dB above the background. Every voice is generated
with Gemini, so no recordings are needed.

    pip install numpy
    python tools/make_noise_test.py media/noisytest.wav

Serve the file over HTTPS, then have Vobiz call your agent's number with an
answer URL that returns:

    <Response><Play>https://your.host/noisytest.wav</Play><Hangup/></Response>

and count the "Barge-in" lines in the agent's log. See the README section
"Background noise and false interruptions".
"""
import asyncio, os, sys, wave
from pathlib import Path
import numpy as np
from dotenv import load_dotenv
from google import genai
from google.genai import types
load_dotenv(Path(__file__).resolve().parent.parent / ".env")
OUT = sys.argv[1] if len(sys.argv) > 1 else "media/noisytest.wav"
c = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options={"api_version": "v1beta"})
SR = 16000
async def say(text, voice):
    cfg = types.LiveConnectConfig(response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))),
        system_instruction="Repeat the user's text exactly, word for word, in a natural Indian English accent. Say nothing else.")
    pcm = bytearray()
    async with c.aio.live.connect(model="gemini-3.1-flash-live-preview", config=cfg) as s:
        await s.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True)
        async for m in s.receive():
            sc = m.server_content
            if sc and sc.model_turn:
                for p in sc.model_turn.parts:
                    if p.inline_data: pcm += p.inline_data.data
            if sc and sc.turn_complete: break
    a = np.frombuffer(bytes(pcm), dtype=np.int16).astype(np.float32) / 32768
    x = np.arange(0, len(a) - 1, 1.5)  # 24 kHz -> 16 kHz
    return np.interp(x, np.arange(len(a)), a).astype(np.float32)
async def main():
    q = await say("Hi Priya, can you tell me in one line what Vobiz does?", "Puck")
    bye = await say("Okay, thank you so much. Goodbye.", "Puck")
    chat = [await say(t, v) for t, v in [
        ("Did you see the match last night, it went right down to the last over.", "Charon"),
        ("I will have one masala chai and a plate of samosas, please.", "Kore"),
        ("The meeting got moved to Thursday, so we have a bit more time.", "Fenrir"),
        ("Yes yes, I told him the same thing yesterday, but he does not listen.", "Leda")]]
    total = 32 * SR
    rng = np.random.default_rng(7)
    bg = np.zeros(total, np.float32)
    for i, ch in enumerate(chat):  # overlapping chatter from other tables, looped
        pos = int((0.4 + i * 1.3) * SR)
        while pos < total:
            seg = ch[: total - pos]; bg[pos:pos + len(seg)] += seg * 0.16
            pos += len(ch) + int(rng.uniform(0.3, 1.5) * SR)
    w = rng.standard_normal(total).astype(np.float32)  # room noise (approx. pink)
    pink = np.convolve(w, np.ones(24) / 24, mode="same") * 0.05
    bg += pink
    for t in rng.uniform(0.5, 31.5, 22):  # cups and plates
        n = int(0.25 * SR); tt = np.arange(n) / SR
        f = rng.uniform(1800, 4200)
        clink = np.sin(2 * np.pi * f * tt) * np.exp(-tt * 28) * rng.uniform(0.12, 0.3)
        s0 = int(t * SR); bg[s0:s0 + n] += clink[: total - s0]
    out = bg.copy()
    qs = int(7.0 * SR); out[qs:qs + len(q)] += q * 0.9
    bs = int(23.0 * SR); out[bs:bs + len(bye)] += bye * 0.9
    out = np.clip(out, -1, 1)
    snr = 10 * np.log10(np.mean((q * 0.9) ** 2) / np.mean(bg ** 2))
    Path(OUT).parent.mkdir(parents=True, exist_ok=True)
    with wave.open(OUT, "wb") as f:
        f.setnchannels(1); f.setsampwidth(2); f.setframerate(SR); f.writeframes((out * 32767).astype(np.int16).tobytes())
    print(f"wrote {OUT}: 32 s; question at 7.0-{7 + len(q)/SR:.1f}s, goodbye at 23.0s; speech-to-background ratio {snr:.1f} dB")
asyncio.run(main())
