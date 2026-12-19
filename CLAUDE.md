# sipai

A small asyncio SIP stack (signaling over TCP plus G.711 RTP media) for connecting phone calls to AI agents.
It was extracted from the SIP interface of [live-proxy](https://github.com/livetok-ai/live-proxy), which uses it.

## Layout

- `src/sipai/message.py`: SIP message parsing, serialization and TCP framing; `SIPError`.
- `src/sipai/server.py`: `SIPServer` (incoming calls) and `Call`. App logic goes in `on_invite` and `on_hangup` hooks.
- `src/sipai/client.py`: `SIPClient` (outgoing calls).
- `src/sipai/media.py`: `RTPPeerConnection`, G.711 RTP audio behind aiortc's `RTCPeerConnection` interface.
- `src/sipai/sdp.py`, `src/sipai/network.py`: SDP and socket helpers.
- `examples/`: runnable echo server and client. `tests/`: pytest suite, including end-to-end calls over loopback.

## Commands

```bash
uv sync                  # install with dev tools
uv run pytest            # all tests; -m "not integration" for unit tests only
uv run ruff check .      # lint (includes docstring rules)
uv run ruff format .     # format
uv run mypy              # strict type checking of src/ and examples/
```

## Before every commit

Run these, in order, and fix every finding before committing:

```bash
uv run ruff format .
uv run ruff check .
uv run mypy
uv run pytest
```

## Rules

- **Stay generic.** The library must not know about LLMs, HTTP callbacks or any one app. App behaviour goes through
  `on_invite`/`on_hangup`, `Call.data`, or constructor parameters. Never read environment variables in `src/`;
  apps such as live-proxy read them and pass the values in.
- **Keep live-proxy working.** live-proxy uses `RTPPeerConnection` in place of aiortc's `RTCPeerConnection`. Do not
  break the methods and events it relies on: `setRemoteDescription`, `createAnswer`, `setLocalDescription`,
  `localDescription`, `addTrack`, `connectionState`, `close`, `getTransceivers`, and the `track` and
  `connectionstatechange` events.
- **Document the public API.** Every public module, class and function needs a Google-style docstring (ruff `D`
  rules enforce this). Update README.md when features or limitations change.
- **Type everything.** mypy runs in strict mode.
- **Dependencies.** The runtime dependencies are aiortc and pyee only. Tools and example-only packages go in the
  `dev` dependency group.
- **Tests.** Add a test for every behaviour change, preferring end-to-end calls between `SIPClient` and `SIPServer`
  over loopback (see `tests/test_end_to_end.py`). Use `port=0` so tests can run in parallel.
