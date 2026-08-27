# kulak

A **push-to-talk voice input daemon** for kiosk / desktop AI agents.
Hold a key, speak, release — your words are cleaned, transcribed, and
forwarded to your agent over a tiny local HTTP API. Optional **wake word**
support runs fully on-device (Vosk), so nothing leaves the box until you
actually speak.

Built as the companion "ear" for the [suret](https://github.com/atmacamavi/suret)
agent body, but it works standalone with anything that accepts an HTTP POST.

## Why push-to-talk instead of always-on listening?

Laptop microphones produce a constant electrical hiss. Always-on VAD either
misses speech or false-triggers constantly. Push-to-talk keeps input under
the user's conscious control and costs almost nothing to run. This design
decision has held up in daily production use on a kiosk laptop since
August 2026.

## Pipeline

```
microphone (arecord, PipeWire 'default', 16kHz mono)
   │
   ├── [PTT held] buffer frames ──► release ──► ffmpeg clean ──► ASR ──► POST to bridge
   │                                            (bandpass 100–4000Hz,
   │                                             noise reduction, loudnorm)
   │
   └── [idle] local Vosk wake-word grammar ──► on trigger, open a
       recording window (with ~1.8s pre-roll) ──► silence closes it ──► same ASR path
```

**ASR providers** (tried in order, with key rotation):
1. `qwen3-asr-flash` via DashScope multimodal API — 52 languages, excellent
   Turkish with LID enabled.
2. Mistral `voxtral-mini-latest` fallback — note: Voxtral does **not**
   officially support Turkish (it once transcribed Turkish into the Arabic
   alphabet); keep it only as a last resort.

**Feedback guard:** while the companion bridge reports state `konuş`
(speaking/TTS playing), wake listening is suspended so the agent never hears
its own voice and re-triggers. A `/sagirlar` push endpoint plus a 1.5s poll
keeps this flag honest even if a push is lost.

## HTTP API (127.0.0.1:8898 by default)

| Method & path | Purpose |
|---|---|
| `GET /durum` | `{"kayit": bool, "sure": seconds}` — is a recording in flight? |
| `POST /basla` | Start recording (push-to-talk down) |
| `POST /bitir` | Stop recording and process it |
| `POST /toggle` | Flip recording state (useful for a single key) |
| `POST /sagirlar` | `{"tts": bool, "chime": bool}` — bridge tells kulak it's making noise |

Recognized text is forwarded to the bridge as
`{"hook_event_name": "sesli_soz", "metin": "..."}`. If ASR returns nothing
usable, a `sesli_duyamadim` event is sent instead so the face can react.

## Files

| File | Role |
|---|---|
| `kulak.py` | The daemon: mic capture, PTT + wake-window state machines, ffmpeg cleaning, ASR dispatch, HTTP server |
| `ptt_keys.py` | Optional: kernel-level (evdev) key watcher — binds Ctrl+Alt+K to PTT and Ctrl+Alt+T/Q to VT switching, independent of the desktop |
| `systemd/*.service.example` | Ready-to-edit unit files for both processes |

## Install

```bash
git clone https://github.com/atmacamavi/kulak
cd kulak
# dependencies
sudo pacman -S alsa-utils ffmpeg      # arecord + ffmpeg
pip install vosk                      # optional: wake word (needs a small TR model)
# optional wake model
#   download a small vosk model to ./models/vosk-tr
```

Configure via environment variables (see below), then:

```bash
python3 kulak.py            # the ear
sudo python3 ptt_keys.py    # optional: physical key binding (needs root for /dev/input)
```

## Configuration (env)

| Variable | Default | Meaning |
|---|---|---|
| `KULAK_HOME` | script dir | Base dir for logs, debug wavs, models |
| `KULAK_PORT` | `8898` | HTTP API port (binds 127.0.0.1 only) |
| `KULAK_BRIDGE_URL` | `http://127.0.0.1:8899` | Where events are forwarded |
| `KULAK_DEVICE` | `default` | ALSA/PipeWire capture device |
| `KULAK_KEYS_FILE` | `$KULAK_HOME/stt_keys.txt` | `provider<TAB>key` lines for the Mistral fallback |
| `KULAK_POOL_KEYS` | `~/.hermes/saha_keys.env` | `QWEN_KEYS=*** key1,key2` pool for qwen3-asr-flash |
| `KULAK_WAKE_WORDS` | `atmaca,admaca,at maca` | Comma list; also drives the wake-only echo filter |
| `KULAK_VOSK_MODEL` | `$KULAK_HOME/models/vosk-tr` | Vosk model dir for wake word |

No secrets live in the code — every key is read from the files above at
runtime.

## Design notes / hard-won lessons

- **Partial-result wake trigger.** Waiting for Vosk's endpoint decision added
  ~1s of latency after the wake word; triggering on the partial result makes
  the window open instantly.
- **Pre-roll buffer (~1.8s).** Frames are always buffered, so a fast
  "wake-word + command" doesn't lose the first syllables.
- **Self-hearing loop prevention.** If TTS starts while a wake window is
  open, the recording is discarded — feeding the agent's own voice back into
  ASR caused a feedback loop in production.
- **Junk transcript filter.** Noise can transcribe to single glyphs (e.g. a
  lone CJK character); such results are dropped and a "didn't catch that"
  event is emitted instead of a silent no-op.
- **Stale-state guard.** If the bridge reports `konuş` for >6 minutes the
  guard is bypassed, so a dead bridge can't deafen wake listening forever.

## License

MIT.
