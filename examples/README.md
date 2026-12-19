# Examples

| Example | What it does |
| --- | --- |
| [echo_server.py](echo_server.py) | Answers every call and plays the caller's audio back. |
| [client.py](client.py) | Calls a SIP URI, sends a tone or an audio file, and records the audio it receives. |

Run the two together:

```bash
uv run python examples/echo_server.py --port 5060
uv run python examples/client.py sip:echo@127.0.0.1:5060 --duration 5 --record echo.wav
```

`echo.wav` should contain the 440 Hz tone. Add `--verbose` to either one to log every SIP message.
