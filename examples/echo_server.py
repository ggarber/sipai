"""SIP echo server: answers every call and plays the caller's audio back.

This is the smallest useful sipai server. To build a voice agent, replace the
echo with a track that plays your AI's audio and read the caller's audio from
the track the ``track`` event gives you.

Run:
    uv run python examples/echo_server.py --port 5060
"""

import argparse
import asyncio
import logging

from aiortc import RTCSessionDescription
from aiortc.mediastreams import MediaStreamTrack

from sipai import Call, RTPPeerConnection, SIPError, SIPServer


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="0.0.0.0", help="address to listen on")
    parser.add_argument("--port", type=int, default=5060, help="SIP TCP port")
    parser.add_argument("--public-host", help="address advertised in SIP and SDP (default: local IP)")
    parser.add_argument("--verbose", action="store_true", help="log every SIP message")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.verbose:
        logging.getLogger("sipai.wire").setLevel(logging.DEBUG)

    server: SIPServer

    async def on_invite(call: Call) -> str:
        logging.info("Call from %s to %s, headers: %s", call.from_uri, call.uri, list(call.headers))
        pc = RTPPeerConnection(public_ip=server.public_host)

        @pc.on("track")
        def on_track(track: MediaStreamTrack) -> None:
            pc.addTrack(track)  # Echo: send back what we receive.

        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=call.offer, type="offer"))
        except ValueError as e:
            await pc.close()
            raise SIPError(488) from e
        await pc.setLocalDescription(await pc.createAnswer())
        call.data = pc
        assert pc.localDescription is not None
        return pc.localDescription.sdp

    async def on_hangup(call: Call) -> None:
        logging.info("Call %s ended (%s)", call.call_id, call.end_reason)
        await call.data.close()

    server = SIPServer(on_invite, on_hangup, host=args.host, port=args.port, public_host=args.public_host)
    await server.start()


if __name__ == "__main__":
    asyncio.run(main())
