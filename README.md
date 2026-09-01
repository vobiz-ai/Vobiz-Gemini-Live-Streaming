# Vobiz XML streaming × Gemini Live

[![ci](https://github.com/vobiz-ai/Vobiz-Gemini-Live-Streaming/actions/workflows/ci.yml/badge.svg)](https://github.com/vobiz-ai/Vobiz-Gemini-Live-Streaming/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

A phone-callable voice agent: Vobiz `<Stream>` XML on one side, the **Gemini
Live API** on the other, bridged by one small FastAPI process.

```
caller ──PSTN──▶ Vobiz ──ws──▶ this server ──ws──▶ Gemini Live
       ◀──────────────  playAudio  ◀───────────  audio + transcripts
```

Gemini Live does STT, the LLM and TTS inside one session, with its own voice
activity detection — so there is no STT vendor, no TTS vendor, and no
turn-taking logic in this repo. What is left is format handling, barge-in and
the Vobiz protocol.

**Verified working** — greeting, transcription, replies, barge-in, and the model
hanging up by itself, over both Vobiz audio formats. See
[Test results](#test-results).

---

## Why the default formats matter

The two directions of a Vobiz bidirectional stream are independent, and Gemini
Live is fixed at 16 kHz in / 24 kHz out. Line them up and no audio is resampled
anywhere in the path:

| Direction | Configured by | Default here | Gemini wants |
|---|---|---|---|
| Vobiz → app | `<Stream contentType>` | `audio/x-l16;rate=16000` | PCM16 mono **16 kHz** ✅ |
| app → Vobiz | `playAudio.media` | L16 @ **24000** | emits PCM16 mono **24 kHz** ✅ |

`audio/x-mulaw;rate=8000` and `audio/x-l16;rate=8000` also work — `audio.py`
converts — but each conversion costs quality and a little latency.

> **Never put `rate=24000` on `<Stream>`.** Vobiz parses the XML and tries, but
> no usable media stream is delivered. 24 kHz belongs only in `playAudio`.

---

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env       # then fill it in
```

You need a [Gemini API key](https://aistudio.google.com/apikey), Vobiz
credentials, and a Vobiz DID to call from. Model names for the Live API change
often, so check which ones your key can use:

```bash
.venv/bin/python models.py
```

---

## Run it

```bash
.venv/bin/python selftest.py --gemini   # 41 checks, no phone call
.venv/bin/python app.py                 # starts ngrok if PUBLIC_URL is empty
.venv/bin/python call.py                # dials TO_NUMBER — pick up and talk
```

`app.py` prints the URLs it is serving:

```
  answer url      https://<public>/answer     (POST)
  hangup url      https://<public>/hangup     (POST)
  stream ws       wss://<public>/ws
  Vobiz -> app    audio/x-l16;rate=16000
  app -> Vobiz    l16/24000 in 20ms frames
```

Inbound calls work the same way — point a Vobiz number's answer URL at
`/answer`.

While a call is up, or after it:

```bash
curl -s localhost:8000/calls | python -m json.tool    # turns + stream events
```

Each call is also written to `data/call-<uuid>.json` when it ends.

---

## Test without spending a phone call

`mock_vobiz.py` **impersonates Vobiz**: it opens the WebSocket, sends a real
`start` event, speaks a prompt as `media` frames paced in real time, answers
`checkpoint` with `playedStream`, and writes the agent's reply to
`media/reply.wav`. It exits non-zero if no audio comes back, so it works in CI.

```bash
.venv/bin/python app.py &
.venv/bin/python mock_vobiz.py
.venv/bin/python mock_vobiz.py --say "What is two plus two?"
.venv/bin/python mock_vobiz.py --greeting-wait 1.2   # talk over the greeting
.venv/bin/python mock_vobiz.py --wav question.wav    # your own mono 16-bit WAV
```

The prompt is spoken by Gemini TTS and cached in `media/`, so no recording and
no second provider is needed.

---

## Test results

Run against `gemini-3.1-flash-live-preview` on 2026-09-01.

| Test | Result |
|---|---|
| `selftest.py --gemini` | 41 passed, 0 failed |
| Greeting plays unprompted | first audio **1.02–1.27 s** after `start` |
| Caller speech transcribed | *"Sorry to interrupt you. What is 2 + 2?"* |
| Agent replies with audio | *"2 plus 2 equals 4."* |
| Barge-in over the greeting | `clearAudio` sent, agent transcript truncates mid-sentence |
| `end_call` tool | tool call → goodbye plays → `playedStream` → stream closed |
| L16 16 kHz in / 24 kHz out | pass, no resampling |
| μ-law 8 kHz in / out | pass — *"Yes, I can hear you loud and clear."* |

And on a real PSTN call (44 s answered, 2189 media frames in, 928 KB played):

| Signal | Result |
|---|---|
| `StartStream` → WebSocket open | 48 ms after the answer XML |
| Gemini session ready | 758 ms after `start` |
| Greeting heard by the caller | `PlayedStream` for `turn-1` |
| Barge-in | 2 × `clearAudio`, each confirmed by a Vobiz `ClearedAudio` |
| Checkpoints | 5 sent, 5 `PlayedStream` callbacks returned |
| `end_call` | goodbye played, then the stream closed and Vobiz ran `<Hangup/>` |
| Line quality | MOS 4.5, jitter 0, packet loss 0.27 %, codec PCMU |
| Billing | voice and stream billed as separate line items, both present only in the CDR — the hangup webhook reports zero cost |

---

## How it works

### The XML

```xml
<Response>
    <Stream bidirectional="true"
            audioTrack="inbound"
            keepCallAlive="true"
            contentType="audio/x-l16;rate=16000"
            statusCallbackUrl="https://.../stream-status"
            statusCallbackMethod="POST">
        wss://.../ws
    </Stream>
    <Hangup/>
</Response>
```

- `bidirectional="true"` is what allows `playAudio` back up the socket.
- `keepCallAlive="true"` holds XML execution while the socket is open. Without
  it Vobiz walks straight on to `<Hangup/>`.
- `audioTrack="inbound"` — caller audio only, so the agent never hears itself.

### Barge-in

Gemini's VAD reports `server_content.interrupted` the moment the caller talks
over the agent. That becomes a Vobiz `clearAudio`, which drops the playback
still queued on the call leg. Skip it and the caller keeps hearing a reply the
model has already abandoned.

### End of turn

After each turn the bridge sends a `checkpoint`. Vobiz answers `playedStream`
once the queued audio has actually played — which is what lets the `end_call`
tool say goodbye *and then* hang up, instead of cutting the caller off
mid-word.

### Files

| File | Role |
|---|---|
| `app.py` | FastAPI: `/answer` XML, `/ws` bridge, `/stream-status`, `/hangup`, `/health`, `/calls` |
| `gemini_live.py` | the bridge — `VobizStream` (playAudio/checkpoint/clearAudio) and `GeminiLiveSession` |
| `audio.py` | μ-law ⇄ PCM16 and resampling, pure Python (`audioop` is gone in 3.13) |
| `call.py` | place an outbound call |
| `mock_vobiz.py` | fake Vobiz client — full conversation, no phone call |
| `selftest.py` | offline checks plus a real Gemini Live session |
| `models.py` | which models your key can use for the Live API |

---

## Gotchas worth knowing

Each of these cost a debugging pass:

- **`session.receive()` yields one turn, then stops.** A bare
  `async for message in session.receive()` exits the `async with`, which closes
  the Gemini socket the instant the greeting finishes; every later frame then
  fails with `sent 1000 (OK)`. It has to be wrapped in an outer loop.
- **Malformed answer XML is not an HTTP error.** Vobiz takes the 200, then drops
  the call about a second later. The only trace is the CDR field
  `hangup_cause_name: "Invalid Answer XML"`. A URL with two query parameters
  contains a bare `&`, which is enough to break the document — escape it.
- **Read `start.mediaFormat` on every connection.** It is the authority on what
  Vobiz is sending, and it changes the moment someone edits the XML.
- **Declaring a sample rate does not resample anything.** Sending 16 kHz bytes
  under `sampleRate: 24000` produces distortion or silence, not an error.
- **`stream_termination_reason: "Connection error"` in the CDR is normal** when
  the app closes the socket itself, as `end_call` does. Vobiz has no separate
  label for a deliberate close by the application.
- **Pin `GEMINI_LANGUAGE` for a real phone line.** With language detection left
  on auto, background noise and accented speech get transcribed as whatever
  language fits best, and the model answers in kind. On an Indian line,
  `en-IN` keeps it steady.
- **24 kHz playback does not mean 24 kHz at the handset.** If the phone leg is
  G.711 at 8 kHz, Vobiz downconverts anyway. The gain is in not degrading the
  TTS before it reaches Vobiz.

---

## What never belongs in the repo

`.gitignore` already covers all of it, but know what you are keeping locally:

| Path | Contents |
|---|---|
| `.env` | your Gemini key and Vobiz auth token |
| `data/*.json` | full transcripts of real calls, keyed by CallUUID |
| `media/reply.wav` | recorded agent audio from the last mock run |
| `*.log` | answer XML, callback payloads and phone numbers |

Transcripts and recordings are personal data in most jurisdictions. If you add
storage, decide on retention before you add the feature, and tell callers.

---

## Configuration

Everything is env-driven — see [`.env.example`](.env.example). The ones worth
tuning:

| Key | Default | Notes |
|---|---|---|
| `GEMINI_MODEL` | `gemini-3.1-flash-live-preview` | `models.py` lists valid ones |
| `GEMINI_VOICE` | `Aoede` | Puck, Charon, Kore, Fenrir, Leda, Orus, Zephyr |
| `GEMINI_LANGUAGE` | *(auto)* | BCP-47, e.g. `en-IN`, `hi-IN` |
| `STREAM_CONTENT_TYPE` | `audio/x-l16;rate=16000` | Vobiz → app. Never 24000 |
| `OUTPUT_SAMPLE_RATE` | `24000` | app → Vobiz |
| `PLAY_CHUNK_MS` | `20` | the docs ask for 20–60 ms |
| `ENABLE_END_CALL` | `true` | lets the model hang up |
| `VAD_SILENCE_MS` | *(API default)* | raise it if the agent interrupts thinking pauses |
| `GREETING_XML` | *(none)* | a `<Speak>` before the stream connects |

---

## Deploying

Any host with a public HTTPS URL and WebSocket support works. Set `PUBLIC_URL`
and ngrok is skipped:

```bash
PUBLIC_URL=https://voice.example.com .venv/bin/python app.py
```

Behind a reverse proxy, WebSocket upgrades on `/ws` must be forwarded, and the
idle timeout has to exceed your longest call.

---

## Docs

- [The Vobiz bidirectional `<Stream>` protocol](docs/vobiz-stream-protocol.md) —
  every event and control message, the format rules, and the failure mode next
  to each one. Useful even if you are bridging to something other than Gemini.
- [Gemini Live API](https://ai.google.dev/gemini-api/docs/live) · [`google-genai` SDK](https://github.com/googleapis/python-genai)
- [Vobiz `<Stream>` reference](https://vobiz.ai/docs/xml/stream) · [audio formats](https://vobiz.ai/docs/xml/stream/audio-formats) · [stream events](https://vobiz.ai/docs/xml/stream/stream-events) · [playAudio](https://vobiz.ai/docs/xml/stream/play-audio)

## Contributing

Contributions are genuinely welcome — **happy to have you be part of this**.
Bug reports, a format combination you got working, a provider you bridged to
instead of Gemini, better resampling, a deployment recipe: all of it is useful.

Two small asks before a pull request:

- run `python selftest.py`, and if the change touches the bridge run
  `python mock_vobiz.py` too and paste what it printed;
- keep real call data out of the diff — no transcripts, recordings, call UUIDs,
  account IDs or phone numbers.

Not sure whether an idea fits, or want to talk through an integration first?
**Reach out** — open an issue, or message
[Piyush Sahoo on LinkedIn](https://www.linkedin.com/in/piyush-s713/).

## Maintainer

Managed and maintained by
**[Piyush Sahoo](https://www.linkedin.com/in/piyush-s713/)** at
[Vobiz](https://vobiz.ai).

## License

[MIT](LICENSE) — use it commercially, fork it, ship it. No warranty.
