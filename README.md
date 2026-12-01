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
hanging up by itself, over both Vobiz audio formats. Last re-verified on
1 December 2026 with `gemini-3.8-live` on an inbound Vobiz number, including a
noisy-café test. See [Test results](#test-results) and
[Background noise and false interruptions](#background-noise-and-false-interruptions).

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

## Choosing a Live model

Measured on 1 December 2026 from a Google Cloud VM in Mumbai (`asia-south1`),
next to Vobiz's India media. Each model heard the same spoken question; the
time is from the end of the caller's speech to the first audio of the reply.

| Model | End of speech → first reply audio | Notes |
|---|---|---|
| `gemini-3.8-live` | **0.79 s** median (0.69–0.93) | newest; the default here |
| `gemini-3.1-flash-live-preview` | **0.76 s** median (0.71–0.78) | effectively tied |
| `gemini-2.5-flash-native-audio-*` (3 versions) | 2.5–4.4 s | native audio; turning thinking off did not help |
| `gemini-3.8-live-extended-thinking` | — | needs a thinking level set; not tried |

All of them take speech in and give speech out inside one Live session, so
there is no separate STT or TTS provider. Only the 2.5 native-audio models
accept native-audio-only options such as affective dialog. For a phone agent,
the 3.x models' extra 2–3 s of speed matters more.

The session is two-way at the connection level: the model keeps listening while
it speaks and stops when the caller talks over it. It still takes turns; it does
not speak and listen over each other the way a full-duplex model does.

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
.venv/bin/python selftest.py --gemini   # offline checks + a real Gemini session, no phone call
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

Re-verified on 1 December 2026 with `gemini-3.8-live`, deployed on a Google
Cloud VM in Mumbai behind Caddy, answering an inbound Vobiz number:

| Test | Result |
|---|---|
| `selftest.py --gemini` | all passed |
| Inbound call to the Vobiz number | greeting, correct answer, `end_call` after the caller's goodbye |
| End of caller speech → first reply audio | about 0.8 s |
| Hindi caller | answered in Hindi |
| Noisy-café test | see [the next section](#background-noise-and-false-interruptions) |

---

## Background noise and false interruptions

On a real line the agent can keep stopping mid-sentence. The cause is Gemini's
voice activity detection, which at the API default treats any speech-like sound
as the caller talking: a conversation at the next table, a TV, clattering
crockery. Each detection interrupts the agent, the noise gets transcribed (often
as some other language) and the model answers it.

This repo handles it in four layers, all set in `.env`:

1. **Less sensitive VAD.** `VAD_START_SENSITIVITY=LOW`, with
   `VAD_PREFIX_PADDING_MS=300` so speech must last 300 ms before it counts.
2. **Proactive audio.** `PROACTIVE_AUDIO=true` lets the model decide not to
   answer audio that is not meant for it.
3. **The prompt.** The system prompt in `.env.example` tells the model there may
   be other people and noise on the line, to ignore speech not directed at it,
   and to stay silent rather than answer something unclear.
4. **A noise gate in the bridge.** `NOISE_GATE=true`. The caller is close to the
   phone; everything else is quieter. The gate tracks the line's background
   level and sends Gemini silence instead of anything below
   `NOISE_GATE_RATIO` × that level. It needs 60 ms of sustained sound to open, so
   clicks and clinks are skipped, keeps 200 ms of audio from before it opened so
   word onsets survive, and stays open 400 ms after speech.

### Measured

`tools/make_noise_test.py` builds a 32 s recording of a caller in a busy café:
chatter from other tables, crockery and room noise, with the caller's question
only about 8.5 dB above it. Vobiz played it into a real call to the agent's
number:

| Setup | Interruptions per call | Caller's question answered |
|---|---|---|
| API defaults | 5, 3 | 0 of 2 (it answered the next table's tea order) |
| Layers 1–3 | 0, 3 | 1 of 2 |
| Layers 1–4, gate at 2.5× | 2, 3, 1 | 3 of 3 |
| Layers 1–4, gate at 4× with 60 ms attack (the defaults here) | 0, 2, 3 | 2 of 3 |
| Quiet line, layers 1–4 | 0–1 | yes |

That test is harsher than most real calls. What still gets through is other
voices almost as loud as the caller; loudness cannot separate those. For that,
put a background-voice-cancellation model (for example Krisp) in front of
Gemini, or use a framework that includes one.

To test your own line:

```bash
pip install numpy
python tools/make_noise_test.py media/noisytest.wav
```

Serve the file over HTTPS and have Vobiz call your agent with an answer URL that
returns `<Response><Play>https://your.host/noisytest.wav</Play><Hangup/></Response>`,
then count `Barge-in` in the log. Lower `NOISE_GATE_RATIO` if quiet callers are
being cut, raise it if background talk still interrupts.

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
| `tools/make_noise_test.py` | builds the noisy-café test recording |
| `deploy/` | systemd unit and Caddyfile for a VM install |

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
- **Pin `GEMINI_LANGUAGE` for a real phone line, but do not rely on it alone.**
  With language detection left on auto, background noise and accented speech
  get transcribed as whatever language fits best, and the model answers in kind.
  `en-IN` keeps an Indian line steadier, yet noise can still come through as
  Spanish or Portuguese; the noise layers above are what stop the model
  answering it.
- **Recent `google-genai` versions need `api_version="v1beta"` for the Live
  API.** Without it the session fails with HTTP 404 and `models.py` lists zero
  Live models. The client here pins it.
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
| `GEMINI_MODEL` | `gemini-3.8-live` | `models.py` lists valid ones |
| `GEMINI_VOICE` | `Aoede` | Puck, Charon, Kore, Fenrir, Leda, Orus, Zephyr |
| `GEMINI_LANGUAGE` | *(auto)* | BCP-47, e.g. `en-IN`, `hi-IN` |
| `STREAM_CONTENT_TYPE` | `audio/x-l16;rate=16000` | Vobiz → app. Never 24000 |
| `OUTPUT_SAMPLE_RATE` | `24000` | app → Vobiz |
| `PLAY_CHUNK_MS` | `20` | the docs ask for 20–60 ms |
| `ENABLE_END_CALL` | `true` | lets the model hang up |
| `VAD_SILENCE_MS` | *(API default)* | `500` in `.env.example`; raise it if the agent interrupts thinking pauses |
| `VAD_START_SENSITIVITY` | *(API default, HIGH)* | `LOW` in `.env.example`, so background sound rarely counts as the caller |
| `VAD_PREFIX_PADDING_MS` | *(API default)* | `300` in `.env.example` |
| `PROACTIVE_AUDIO` | `false` | `true` in `.env.example` |
| `NOISE_GATE` | `false` | `true` in `.env.example`; see the noise section |
| `NOISE_GATE_RATIO` | `2.5` | `4` in `.env.example`; × the line's background level |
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

### On a VM, next to Vobiz media

For Indian numbers, a VM in Mumbai (Google Cloud `asia-south1`) keeps the
round trip to Vobiz short. An `e2-small` is enough for a demo line. The reference
deployment uses Debian 12, Caddy for TLS and systemd:

```bash
sudo apt-get install -y python3-venv caddy        # Caddy from its official apt repo
sudo mkdir -p /opt/gemlive && sudo cp -r . /opt/gemlive && cd /opt/gemlive
sudo python3 -m venv venv && sudo venv/bin/pip install -r requirements.txt
sudo cp .env.example .env                            # set PUBLIC_URL, HTTP_PORT and the prompt
sudo install -m 600 /dev/null .secrets               # GEMINI_API_KEY, VOBIZ_AUTH_ID, VOBIZ_AUTH_TOKEN
sudo cp deploy/gemlive.service /etc/systemd/system/ && sudo systemctl enable --now gemlive
sudo cp deploy/Caddyfile.example /etc/caddy/Caddyfile && sudo systemctl reload caddy
```

Open ports 80 and 443 to the VM. Then, in the Vobiz console, create an
application whose answer URL is `https://<your host>/answer` (POST) and hangup
URL is `https://<your host>/hangup`, and link your number to it. Calls to the
number now reach the agent.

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
