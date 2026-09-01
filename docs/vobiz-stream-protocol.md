# The Vobiz bidirectional `<Stream>` protocol

A reference for the half of this bridge that is not Gemini. Everything here was
confirmed by running live calls against it; where a detail is easy to get wrong,
the failure mode is written next to it.

---

## 1. The XML

```xml
<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Stream bidirectional="true"
            audioTrack="inbound"
            keepCallAlive="true"
            contentType="audio/x-l16;rate=16000"
            statusCallbackUrl="https://example.com/stream-status"
            statusCallbackMethod="POST">
        wss://example.com/ws
    </Stream>
    <Hangup/>
</Response>
```

| Attribute | Why it matters |
|---|---|
| `bidirectional="true"` | without it the socket is receive-only and `playAudio` is ignored |
| `keepCallAlive="true"` | holds XML execution while the socket is open; without it Vobiz walks straight on to the next element |
| `audioTrack="inbound"` | caller audio only, so the agent never hears its own playback |
| `contentType` | controls **Vobiz → app** only. Not the playback format |
| `statusCallbackUrl` | HTTP mirror of the socket lifecycle: `StartStream`, `PlayedStream`, `ClearedAudio`, `DroppedStream`, `StopStream` |

**Malformed XML is not an HTTP error.** Vobiz accepts the 200 and drops the call
about a second later. The only trace is the CDR field
`hangup_cause_name: "Invalid Answer XML"` with `hangup_source: Error`. A URL
carrying two query parameters contains a bare `&`, which is by itself enough to
invalidate the document — escape it.

If the session must be recorded, `<Record/>` and `<Stream>` are **siblings**;
never nest them. Watch the Record `action` URL: if it answers `<Hangup/>`, the
call ends before `<Stream>` ever runs.

---

## 2. Audio formats

The two directions are independent and may differ.

| Direction | Set by | Supported |
|---|---|---|
| Vobiz → app | `<Stream contentType>` / `start.mediaFormat` | L16/8000, L16/16000, μ-law/8000 |
| app → Vobiz | `playAudio.media` | L16/8000, L16/16000, L16/24000, μ-law/8000 |

**Inbound L16 at 24 kHz does not work.** The XML parses and the platform
attempts the stream, but the application never receives usable media. 24 kHz is
valid only on `playAudio`. This is why the working combination for a 24 kHz TTS
engine is 16 kHz in, 24 kHz out.

Declaring a rate does not resample anything. Sending 16 kHz bytes under
`sampleRate: 24000` yields distortion or silence, not an error.

### Frame sizes

Send 20–60 ms per `playAudio`. 20 ms gives responsive barge-in and predictable
queueing.

```
bytes = sample_rate × bytes_per_sample × seconds
```

| Format | 20 ms |
|---|---:|
| μ-law/8000 | 160 |
| L16/8000 | 320 |
| L16/16000 | 640 |
| L16/24000 | 960 |

L16 means signed 16-bit, mono, little-endian, **raw** — no RIFF/WAV or other
container header — base64-encoded.

---

## 3. Events from Vobiz

### `start`

```json
{
  "sequenceNumber": 0,
  "event": "start",
  "start": {
    "callId": "<call uuid>",
    "streamId": "<stream uuid>",
    "tracks": ["inbound"],
    "mediaFormat": { "encoding": "audio/x-l16", "sampleRate": 16000 }
  }
}
```

Read `start.mediaFormat` on **every** connection and decode accordingly. It is
the authority on what is arriving, and it changes the moment someone edits the
XML. Keep the `streamId` — later control messages need it.

### `media`

One frame of caller audio, `media.payload` base64-encoded in the format
`start.mediaFormat` declared.

### `dtmf`

`dtmf.digit` — a keypad press. Worth forwarding to the model as text; a caller
who is asked for a number will often type it.

### `playedStream`

The confirmation that a `checkpoint` has been reached, i.e. the audio queued
before it has finished playing. The matching HTTP callback is `PlayedStream`.

### `clearedAudio`

Confirmation that a `clearAudio` flushed the queue.

### `stop`

The stream is ending. Tear the model session down here.

---

## 4. Messages to Vobiz

### `playAudio`

```json
{
  "event": "playAudio",
  "streamId": "<stream uuid>",
  "media": {
    "contentType": "audio/x-l16",
    "sampleRate": 24000,
    "payload": "<base64 raw PCM16 LE mono>"
  }
}
```

### `checkpoint`

```json
{ "event": "checkpoint", "streamId": "<stream uuid>", "name": "turn-1" }
```

Sent after the last frame of an utterance. Completion arrives twice: as a
`playedStream` socket event and as a `PlayedStream` HTTP callback. This is the
only reliable way to know the caller actually *heard* something — which is what
makes "say goodbye, then hang up" possible instead of cutting the caller off.

A checkpoint discarded by `clearAudio` may never complete. Do not block on one.

### `clearAudio`

```json
{ "event": "clearAudio", "streamId": "<stream uuid>" }
```

Drops playback still queued on the call leg. This is barge-in: the model decides
it was interrupted, and this is what stops the caller hearing a reply that has
already been abandoned. Queued audio can be seconds long, so without it the
agent talks over the caller for the rest of that utterance.

---

## 5. Closing the stream

Closing the WebSocket from the application ends the stream, and Vobiz continues
with the element after `<Stream>` — which is why `<Hangup/>` follows it here.

Expect two things that look like errors and are not:

- the HTTP callback `DroppedStream` with
  `Error: "connection disconnected with the remote service"`
- the CDR's `stream_termination_reason: "Connection error"`

Neither distinguishes a deliberate close by the application from a real fault.

---

## 6. Billing and quality

Streaming is billed as its own line item alongside the voice leg, and **both
appear only in the CDR** — the hangup webhook reports zero cost regardless.
`GET /api/v1/account/{auth_id}/cdr/{call_uuid}` returns them under `data`, and
they are already settled by the time the hangup webhook arrives.

CDR-only fields worth reading: `total_cost`, `stream_cdrs[].billed_amount`,
`billsec`, `mos`, `jitter`, `packet_loss`, `codec`, `ring_time`,
`hangup_disposition`.

Two timing traps:

- the webhook's `Duration` counts **answered** seconds; the CDR's `duration`
  is wall clock **including ringing**. They disagree on every call.
- billing rounds up to a 60-second minimum pulse — `rounded_bill_duration: 60`
  for a 44-second stream.

Note that 24 kHz playback does not mean 24 kHz at the handset. If the phone leg
negotiated G.711 (`codec: PCMU`), Vobiz downconverts anyway. The benefit of
24 kHz is not degrading the TTS *before* it reaches Vobiz.
