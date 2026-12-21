# sipai

**sipai** is a small asyncio SIP stack for Python, built to connect phone calls to AI.

It started as the SIP interface of [live-proxy](https://github.com/livetok-ai/live-proxy), which connects
callers to speech-to-speech models such as Gemini Live and the OpenAI Realtime API. It is now a
library of its own, so any Python voice agent can answer and place calls.

sipai handles SIP signaling and RTP audio. Your code decides what to do with each call. The media side
uses the same interface as aiortc's `RTCPeerConnection`, so one code path can serve both WebRTC browser
sessions and phone calls.

```
   Phone / PSTN ──► SIP trunk or PBX ──SIP/TCP──► SIPServer ──on_invite(call)──► your agent
                                     ◄──RTP G.711──► RTPPeerConnection ◄──audio frames──► (LLM, TTS, ...)
```

## Features

- **Incoming calls**: `SIPServer` handles INVITE, ACK, CANCEL, BYE and OPTIONS, and answers re-INVITEs
  (session refresh) without dropping the call.
- **Outgoing calls**: `SIPClient` places calls and hangs up.
- **Hooks**: `on_invite(call)` returns the SDP answer, or raises `SIPError(486)` to reject the call;
  `on_hangup(call)` runs once per answered call, whichever side ended it.
- **Hang up from the server**: `server.hangup(call)` sends BYE, for example when the agent decides
  the conversation is over.
- **Call metadata**: Request-URI, From and To URIs, and every header (including custom `X-` headers
  from your trunk), so you can route each call to the right agent, prompt or customer.
- **G.711 audio**: PCMU and PCMA, chosen from the caller's offer. Uses symmetric RTP, so callers
  behind NAT work, and ignores comfort noise and DTMF packets.
- **aiortc-compatible media**: `RTPPeerConnection` provides `setRemoteDescription`, `createAnswer`,
  `addTrack`, and the `track` and `connectionstatechange` events.
- **Robust parsing**: passes the [RFC 4475](https://www.rfc-editor.org/rfc/rfc4475) SIP torture tests, and
  answers malformed or unsupported requests with the status RFC 3261 calls for (400, 405, 415, 416, 420,
  481, 501, 505...). Interoperability is checked against [SIPp](https://sipp.sourceforge.net).
- **Configurable**: RTP port ranges for firewalls, an advertised public address for NAT, and
  `sipai.wire` logging of every SIP message.
- **Typed and documented**: full type hints (`py.typed`), checked with mypy `--strict`, and docstrings
  on the whole public API.

## Use cases

- **AI phone agents**: answer calls to a phone number with a speech-to-speech model or an STT → LLM → TTS
  pipeline.
- **Outbound calls**: have an agent call customers for reminders, surveys or follow-ups.
- **WebRTC and phone in one service**: reuse your aiortc media pipeline for calls from a SIP trunk
  (Twilio, Telnyx, Vonage, ...) or a PBX (Asterisk, FreeSWITCH).
- **Testing voice bots**: script calls with `SIPClient` to load-test or regression-test your agent.

## Install

```bash
pip install sipai      # or: uv add sipai
```

Requires Python 3.11+. The only dependencies are [aiortc](https://github.com/aiortc/aiortc) and
[pyee](https://github.com/jfhbrook/pyee).

## Quick start

An echo server, the smallest useful agent:

```python
import asyncio

from aiortc import RTCSessionDescription

from sipai import Call, RTPPeerConnection, SIPServer


async def on_invite(call: Call) -> str:
    pc = RTPPeerConnection(public_ip=server.public_host)
    pc.on("track", pc.addTrack)  # echo the caller's audio back
    await pc.setRemoteDescription(RTCSessionDescription(sdp=call.offer, type="offer"))
    await pc.setLocalDescription(await pc.createAnswer())
    call.data = pc
    return pc.localDescription.sdp


async def on_hangup(call: Call) -> None:
    await call.data.close()


server = SIPServer(on_invite, on_hangup, port=5060)
asyncio.run(server.start())
```

To build an agent instead, read the caller's audio from the track passed to the `track` event
(8 kHz mono `av.AudioFrame`s), and call `pc.addTrack(...)` with a `MediaStreamTrack` that produces
your agent's audio. sipai resamples it to 8 kHz.

Placing a call:

```python
pc = RTPPeerConnection()
pc.addTrack(my_audio_track)
await pc.setLocalDescription(await pc.createOffer())

async with SIPClient("pbx.example.com", 5060) as client:
    answer = await client.call("sip:+15551234567@pbx.example.com", pc.localDescription.sdp)
    await pc.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
    await client.hung_up.wait()
```

## Try it

Run the echo server and call it with the example client. The client sends a 440 Hz tone and records what
comes back:

```bash
uv sync
uv run python examples/echo_server.py --port 5060 --verbose
# in another terminal
uv run python examples/client.py sip:echo@127.0.0.1:5060 --duration 5 --record echo.wav
```

`echo.wav` should contain the tone. Use `--play some.wav` to send a file instead.

To test with a softphone, use one that supports SIP over TCP, such as [Linphone](https://www.linphone.org/)
or MicroSIP. Set the transport to TCP and call `sip:echo@<your-ip>:5060`.

## Development

The package uses the `src/` layout recommended by the
[Python Packaging User Guide](https://packaging.python.org/en/latest/discussions/src-layout-vs-flat-layout/), so
tests always run against the installed package rather than the files in the working directory.

```
src/sipai/      the package
tests/          pytest suite: test_<module>.py unit tests, plus test_end_to_end.py
examples/       runnable scripts
```

### Tests

```bash
uv sync                                   # install sipai and the dev tools into .venv
uv run pytest                             # all tests
uv run pytest -m "not integration"        # unit tests only (fast, no sockets between peers)
uv run pytest -m integration              # end-to-end calls over loopback
uv run pytest tests/test_message.py -k tag  # one file, filtered by test name
uv run pytest --cov --cov-report=term-missing  # with coverage
```

Async tests are plain `async def test_...` functions (pytest-asyncio runs in `auto` mode). Name test files
`test_<module>.py` after the module they cover.

### Conformance tests

Two standard SIP test suites run against sipai:

- **RFC 4475 torture tests** ([tests/rfc4475/](tests/rfc4475/)): the 49 test messages from
  [RFC 4475](https://www.rfc-editor.org/rfc/rfc4475), sent to a `SIPServer` over TCP. They run with the rest of the
  pytest suite: `uv run pytest tests/test_rfc4475.py`.
- **SIPp** ([tests/sipp/](tests/sipp/)): [SIPp](https://sipp.sourceforge.net) places 20 calls (10 at once) to the
  echo server, runs a re-INVITE and an error-response scenario against it, and answers a call from the example
  client. Run it with:

  ```bash
  tests/sipp/run.sh
  ```

  It uses `sipp` if installed (`apt install sip-tester` or `brew install sipp`), and otherwise builds a SIPp image
  from [tests/sipp/Dockerfile](tests/sipp/Dockerfile) and runs it in Docker. Set `SIPP_SERVER_PORT` and
  `SIPP_UAS_PORT` to change the ports it uses (15060 and 15070).

### Linting

```bash
uv run ruff check .          # lint, including docstring rules (pydocstyle, Google style)
uv run ruff format .         # format
uv run mypy                  # strict type checking
uv run pre-commit install    # run ruff and mypy on every commit
```

## Limitations

sipai keeps a small scope. Things it does not do yet:

- SIP over UDP or TLS. Only TCP is supported for now, so configure your trunk for TCP.
- Digest authentication and REGISTER, so it can't register with a provider that requires them.
- Codecs other than G.711 (no Opus or G.722), SRTP, RTCP, and DTMF (RFC 4733).
- Media changes in re-INVITEs (hold, a new remote address). The original media session is kept.
- 2xx retransmission until ACK. TCP makes this unnecessary in practice.

## License

MIT
