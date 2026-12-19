"""SIP client: calls a SIP URI, sends audio and records what comes back.

Sends a 440 Hz tone, or a file with ``--play``, and writes the received audio
to a WAV file. Against ``echo_server.py`` the recording contains your own audio.

Run:
    uv run python examples/client.py sip:echo@127.0.0.1:5060 --duration 5 --record echo.wav
"""

import argparse
import asyncio
import fractions
import logging
import math
import time
from urllib.parse import urlparse

import numpy as np
from aiortc import RTCSessionDescription
from aiortc.contrib.media import MediaPlayer, MediaRecorder
from aiortc.mediastreams import MediaStreamTrack
from av import AudioFrame

from sipai import RTPPeerConnection, SIPClient

SAMPLE_RATE = 8000
SAMPLES = 160  # 20 ms


class ToneTrack(MediaStreamTrack):
    """Sine wave audio, paced in real time."""

    kind = "audio"

    def __init__(self, frequency: float = 440.0) -> None:
        """Create a tone at ``frequency`` Hz."""
        super().__init__()
        self._frequency = frequency
        self._pts = 0
        self._start: float | None = None

    async def recv(self) -> AudioFrame:
        """Return the next 20 ms of tone."""
        if self._start is None:
            self._start = time.monotonic()
        await asyncio.sleep(max(0.0, self._start + self._pts / SAMPLE_RATE - time.monotonic()))
        t = (np.arange(SAMPLES) + self._pts) / SAMPLE_RATE
        samples = (0.3 * 32767 * np.sin(2 * math.pi * self._frequency * t)).astype(np.int16)
        frame = AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = SAMPLE_RATE
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, SAMPLE_RATE)
        self._pts += SAMPLES
        return frame


def server_address(uri: str) -> tuple[str, int]:
    """Return the host and port of a ``sip:user@host:port`` URI."""
    parsed = urlparse(uri.replace("sip:", "sip://", 1).split(";", 1)[0])
    return parsed.hostname or "127.0.0.1", parsed.port or 5060


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("uri", help="SIP URI to call, e.g. sip:echo@127.0.0.1:5060")
    parser.add_argument("--duration", type=float, default=5.0, help="seconds before hanging up")
    parser.add_argument("--play", help="audio file to send instead of a tone")
    parser.add_argument("--record", default="received.wav", help="WAV file for the received audio")
    parser.add_argument("--header", action="append", default=[], help="extra INVITE header, e.g. X-Lang:en")
    parser.add_argument("--verbose", action="store_true", help="log every SIP message")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.verbose:
        logging.getLogger("sipai.wire").setLevel(logging.DEBUG)

    host, port = server_address(args.uri)
    recorder = MediaRecorder(args.record)
    pc = RTPPeerConnection(public_ip="127.0.0.1" if host in ("127.0.0.1", "localhost") else None)
    source = MediaPlayer(args.play).audio if args.play else ToneTrack()
    if source is None:
        parser.error(f"{args.play} has no audio")
    pc.addTrack(source)
    tasks: set[asyncio.Task[None]] = set()

    @pc.on("track")
    def on_track(track: MediaStreamTrack) -> None:
        recorder.addTrack(track)
        tasks.add(asyncio.ensure_future(recorder.start()))

    offer = await pc.createOffer()
    await pc.setLocalDescription(offer)
    headers = [tuple(h.split(":", 1)) for h in args.header]

    async with SIPClient(host, port) as client:
        answer = await client.call(args.uri, offer.sdp, headers=[(k.strip(), v.strip()) for k, v in headers])
        await pc.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
        logging.info("Call answered, codec payload type %d", pc.payload_type)
        try:
            await asyncio.wait_for(client.hung_up.wait(), args.duration)
            logging.info("Remote party hung up")
        except TimeoutError:
            await client.hangup()

    await pc.close()
    await recorder.stop()
    logging.info("Received audio written to %s", args.record)


if __name__ == "__main__":
    asyncio.run(main())
