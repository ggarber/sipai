"""Calls between SIPClient and SIPServer over loopback, with real RTP media."""

import asyncio

import numpy as np
import pytest
from aiortc import RTCSessionDescription
from aiortc.mediastreams import AudioStreamTrack, MediaStreamTrack

from sipai import Call, CallState, RTPPeerConnection, SIPClient, SIPError, SIPServer

pytestmark = pytest.mark.integration


class EchoApp:
    """on_invite/on_hangup hooks that echo audio, recording what the server saw."""

    def __init__(self, delay: float = 0.0, reject: int | None = None) -> None:
        self.delay = delay
        self.reject = reject
        self.hangups: list[Call] = []

    async def on_invite(self, call: Call) -> str:
        if self.reject:
            raise SIPError(self.reject)
        pc = RTPPeerConnection(public_ip="127.0.0.1", bind_host="127.0.0.1")
        pc.on("track", pc.addTrack)
        await pc.setRemoteDescription(RTCSessionDescription(sdp=call.offer, type="offer"))
        await pc.setLocalDescription(await pc.createAnswer())
        call.data = pc
        await asyncio.sleep(self.delay)
        return str(pc.localDescription.sdp)

    async def on_hangup(self, call: Call) -> None:
        self.hangups.append(call)
        await call.data.close()


class Tone(AudioStreamTrack):
    """aiortc's paced silence track, with a non-zero signal."""

    async def recv(self):  # type: ignore[no-untyped-def]
        frame = await super().recv()
        samples = np.full((1, frame.samples), 8000, dtype=np.int16)
        frame.planes[0].update(samples.tobytes())
        return frame


async def start_server(app: EchoApp) -> SIPServer:
    server = SIPServer(app.on_invite, app.on_hangup, host="127.0.0.1", port=0)
    await server.bind()
    return server


async def client_pc() -> RTPPeerConnection:
    pc = RTPPeerConnection(public_ip="127.0.0.1", bind_host="127.0.0.1")
    pc.addTrack(Tone())
    await pc.setLocalDescription(await pc.createOffer())
    return pc


async def test_call_echoes_audio_and_hangs_up():
    app = EchoApp()
    server = await start_server(app)
    pc = await client_pc()
    received: asyncio.Queue[MediaStreamTrack] = asyncio.Queue()
    pc.on("track", received.put_nowait)

    async with SIPClient("127.0.0.1", server.port) as client:
        answer = await client.call("sip:echo@127.0.0.1", pc.localDescription.sdp, headers=[("X-Test", "1")])
        await pc.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
        (call,) = server.calls.values()
        assert call.state is CallState.ANSWERED
        assert call.headers["X-Test"] == "1"

        track = await asyncio.wait_for(received.get(), 5)
        frame = await asyncio.wait_for(track.recv(), 5)
        assert frame.sample_rate == 8000
        assert np.abs(frame.to_ndarray()).max() > 1000  # the tone came back

        await client.hangup()
        await asyncio.sleep(0.1)

    assert app.hangups == [call]
    assert call.end_reason == "remote"
    assert server.calls == {}
    await pc.close()
    await server.stop()


async def test_rejected_call_raises_sip_error():
    server = await start_server(EchoApp(reject=486))
    async with SIPClient("127.0.0.1", server.port) as client:
        with pytest.raises(SIPError) as exc:
            await client.call("sip:busy@127.0.0.1", (await client_pc()).localDescription.sdp)
    assert exc.value.status == 486
    assert server.calls == {}
    await server.stop()


async def test_server_hangup_sends_bye():
    app = EchoApp()
    server = await start_server(app)
    pc = await client_pc()
    async with SIPClient("127.0.0.1", server.port) as client:
        await client.call("sip:echo@127.0.0.1", pc.localDescription.sdp)
        (call,) = server.calls.values()
        await server.hangup(call)
        await asyncio.wait_for(client.hung_up.wait(), 5)
    assert app.hangups == [call]
    assert call.end_reason == "local"
    await pc.close()
    await server.stop()


async def test_bye_while_ringing_cancels_and_cleans_up():
    app = EchoApp(delay=0.5)
    server = await start_server(app)
    pc = await client_pc()
    async with SIPClient("127.0.0.1", server.port) as client:
        task = asyncio.ensure_future(client.call("sip:echo@127.0.0.1", pc.localDescription.sdp))
        await asyncio.sleep(0.1)
        (call,) = server.calls.values()
        await server._cancel(call)  # same path as CANCEL or an early BYE
        with pytest.raises(SIPError) as exc:
            await task
        assert exc.value.status == 487
        await asyncio.sleep(0.6)  # let on_invite finish
    assert call.end_reason == "cancelled"
    assert app.hangups == [call]  # resources from on_invite were released
    await pc.close()
    await server.stop()


async def test_options_and_unknown_methods():
    server = await start_server(EchoApp())
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    base = "Via: SIP/2.0/TCP 127.0.0.1;branch=z9hG4bKx\r\nFrom: <sip:a@b>;tag=1\r\nTo: <sip:c@d>\r\nCall-ID: x\r\n"
    writer.write(f"OPTIONS sip:c@d SIP/2.0\r\n{base}CSeq: 1 OPTIONS\r\n\r\n".encode())
    writer.write(f"INFO sip:c@d SIP/2.0\r\n{base}CSeq: 2 INFO\r\n\r\n".encode())
    writer.write(f"FOO sip:c@d SIP/2.0\r\n{base}CSeq: 3 FOO\r\n\r\n".encode())
    from sipai.message import read_message

    responses = [await read_message(reader) for _ in range(3)]
    statuses = sorted(m.status_code for m in responses if m)
    assert statuses == [200, 405, 501]  # known but unsupported methods get 405, unknown ones 501
    writer.close()
    await server.stop()
