"""RTP audio transport with an aiortc ``RTCPeerConnection``-like interface.

:class:`RTPPeerConnection` lets code written for aiortc's ``RTCPeerConnection``
handle a plain RTP/AVP call (no ICE, no DTLS-SRTP) as used by SIP trunks and
phones: tracks, SDP offer/answer and the ``track`` and ``connectionstatechange``
events work the same way.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import socket
from typing import Any, Literal, cast

from aiortc import RTCSessionDescription
from aiortc.codecs.base import Decoder, Encoder
from aiortc.codecs.g711 import PcmaDecoder, PcmaEncoder, PcmuDecoder, PcmuEncoder
from aiortc.jitterbuffer import JitterFrame
from aiortc.mediastreams import MediaStreamError, MediaStreamTrack
from aiortc.rtp import RtpPacket
from av.frame import Frame
from pyee.asyncio import AsyncIOEventEmitter

from sipai import sdp as sdplib
from sipai.network import bind_udp_socket, get_local_ip

logger = logging.getLogger(__name__)

SAMPLES_PER_PACKET = 160  # 20 ms at 8 kHz

ConnectionState = Literal["new", "connected", "closed"]


def _codecs(payload_type: int) -> tuple[Encoder, Decoder]:
    if payload_type == 8:
        return PcmaEncoder(), PcmaDecoder()
    return PcmuEncoder(), PcmuDecoder()


class RTPAudioTrack(MediaStreamTrack):
    """Audio track that yields the frames decoded from received RTP packets."""

    kind = "audio"

    def __init__(self) -> None:
        """Create an empty track."""
        super().__init__()
        self._queue: asyncio.Queue[Frame | None] = asyncio.Queue()

    def _put(self, frame: Frame | None) -> None:
        self._queue.put_nowait(frame)

    async def recv(self) -> Frame:
        """Return the next decoded audio frame (8 kHz mono s16).

        Raises:
            MediaStreamError: The track has ended.
        """
        if self.readyState != "live":
            raise MediaStreamError
        frame = await self._queue.get()
        if frame is None:
            self.stop()
            raise MediaStreamError
        return frame


class _RTPProtocol(asyncio.DatagramProtocol):
    def __init__(self, pc: RTPPeerConnection) -> None:
        self._pc = pc

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._pc._on_datagram(data, addr)


class RTPPeerConnection(AsyncIOEventEmitter):
    """A G.711 RTP audio session that mimics aiortc's ``RTCPeerConnection``.

    Supports one bidirectional audio stream using PCMU (payload type 0) or PCMA
    (payload type 8). The codec is the first one in the remote SDP that sipai
    supports. RTP is sent to the address in the remote SDP until the first packet
    arrives, then to the packet's source address (symmetric RTP), which handles
    peers behind NAT.

    Events:
        track: A remote :class:`RTPAudioTrack`, emitted when the first RTP packet arrives.
        connectionstatechange: :attr:`connectionState` changed.

    Example:
        ```python
        pc = RTPPeerConnection(public_ip="203.0.113.10")
        pc.on("track", lambda track: pc.addTrack(track))  # echo
        await pc.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
        await pc.setLocalDescription(await pc.createAnswer())
        answer_sdp = pc.localDescription.sdp
        ```
    """

    def __init__(
        self,
        public_ip: str | None = None,
        *,
        bind_host: str = "0.0.0.0",
        port_range: tuple[int, int] | None = None,
        session_name: str = "sipai",
    ) -> None:
        """Bind the local RTP socket.

        Args:
            public_ip: Address advertised in the SDP. Defaults to the local IP address.
            bind_host: Address the RTP socket binds to.
            port_range: Inclusive ``(min, max)`` range for the RTP port. Defaults to any free port.
            session_name: Value of the SDP ``s=`` line.
        """
        super().__init__()
        self._socket: socket.socket | None = bind_udp_socket(bind_host, port_range)
        self._public_ip = public_ip or get_local_ip()
        self._session_name = session_name
        self._transport: asyncio.DatagramTransport | None = None
        self._started = asyncio.Event()
        self._state: ConnectionState = "new"
        self._remote_address: tuple[str, int] | None = None
        self._latched = False
        self._remote_sdp: RTCSessionDescription | None = None
        self._local_sdp: RTCSessionDescription | None = None
        self._payload_type = 0
        self._encoder, self._decoder = _codecs(self._payload_type)
        self._local_track: MediaStreamTrack | None = None
        self._remote_track = RTPAudioTrack()
        self._send_task: asyncio.Task[None] | None = None
        self._recv_timestamp = 0
        self._ssrc = secrets.randbits(32)
        self._sequence_number = secrets.randbits(16)
        self._timestamp_offset = secrets.randbits(32)

    @property
    def connectionState(self) -> ConnectionState:  # noqa: N802 - aiortc-compatible name
        """``new`` until the first RTP packet arrives, then ``connected``, then ``closed``."""
        return self._state

    @property
    def localDescription(self) -> RTCSessionDescription | None:  # noqa: N802
        """The local SDP set with :meth:`setLocalDescription`."""
        return self._local_sdp

    @property
    def remoteDescription(self) -> RTCSessionDescription | None:  # noqa: N802
        """The remote SDP set with :meth:`setRemoteDescription`."""
        return self._remote_sdp

    @property
    def local_port(self) -> int:
        """The local UDP port RTP is received on."""
        if self._socket is None:
            raise RuntimeError("connection is closed")
        return int(self._socket.getsockname()[1])

    @property
    def payload_type(self) -> int:
        """The RTP payload type in use: 0 (PCMU) or 8 (PCMA)."""
        return self._payload_type

    def addTrack(self, track: MediaStreamTrack) -> None:  # noqa: N802
        """Send the audio of ``track`` to the peer. Only the first track added is used.

        Args:
            track: An audio track producing ``av.AudioFrame`` objects in s16 format.
        """
        if self._local_track is not None or self._state == "closed":
            return
        if track.kind != "audio":
            raise ValueError("only audio tracks are supported")
        self._local_track = track
        self._send_task = asyncio.ensure_future(self._run_send())

    async def createOffer(self) -> RTCSessionDescription:  # noqa: N802
        """Create an SDP offer listing every supported codec."""
        return RTCSessionDescription(sdp=self._build_sdp(list(sdplib.CODECS)), type="offer")

    async def createAnswer(self) -> RTCSessionDescription:  # noqa: N802
        """Create an SDP answer with the codec chosen from the remote offer."""
        return RTCSessionDescription(sdp=self._build_sdp([self._payload_type]), type="answer")

    async def setRemoteDescription(self, description: RTCSessionDescription) -> None:  # noqa: N802
        """Apply the remote SDP: choose the codec and the initial RTP destination.

        Args:
            description: The remote offer or answer.

        Raises:
            ValueError: The SDP has no audio stream with a supported codec.
        """
        audio = sdplib.parse_audio(description.sdp)
        if audio is None:
            raise ValueError("remote SDP has no audio stream")
        payload_type = sdplib.choose_payload_type(audio.payload_types)
        if payload_type is None:
            raise ValueError(f"no supported codec in remote SDP (offered {audio.payload_types})")
        if payload_type != self._payload_type:
            self._payload_type = payload_type
            self._encoder, self._decoder = _codecs(payload_type)
        if audio.host and audio.port and audio.host != "0.0.0.0" and not self._latched:
            self._remote_address = (audio.host, audio.port)
        self._remote_sdp = description

    async def setLocalDescription(self, description: RTCSessionDescription) -> None:  # noqa: N802
        """Set the local SDP and start receiving RTP.

        Args:
            description: The description from :meth:`createOffer` or :meth:`createAnswer`.
        """
        self._local_sdp = description
        if self._transport is None and self._socket is not None:
            loop = asyncio.get_running_loop()
            transport, _ = await loop.create_datagram_endpoint(lambda: _RTPProtocol(self), sock=self._socket)
            self._transport = transport
            self._started.set()

    def getTransceivers(self) -> list[Any]:  # noqa: N802
        """Return an empty list; transceivers are not modelled."""
        return []

    async def close(self) -> None:
        """Stop sending and receiving, close the socket and end the remote track."""
        if self._state == "closed":
            return
        self._set_state("closed")
        if self._send_task is not None:
            self._send_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._send_task
        if self._transport is not None:
            self._transport.close()
        elif self._socket is not None:
            self._socket.close()
        self._socket = None
        self._transport = None
        self._started.set()  # Unblock a sender still waiting to start.
        self._remote_track._put(None)

    def _build_sdp(self, payload_types: list[int]) -> str:
        return sdplib.build_audio(self._public_ip, self.local_port, payload_types, self._session_name)

    def _set_state(self, state: ConnectionState) -> None:
        if self._state != state:
            self._state = state
            self.emit("connectionstatechange")

    def _on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._state == "closed":
            return
        try:
            packet = RtpPacket.parse(data)
        except ValueError:
            return
        if packet.payload_type != self._payload_type:
            return  # Comfort noise, DTMF events, RTCP, ...
        if not self._latched:
            self._latched = True
            self._remote_address = addr
            self._set_state("connected")
            self.emit("track", self._remote_track)

        # pts counts the samples received so far, starting at 0.
        for frame in self._decoder.decode(JitterFrame(data=packet.payload, timestamp=self._recv_timestamp)):
            self._remote_track._put(frame)
        self._recv_timestamp += SAMPLES_PER_PACKET

    async def _run_send(self) -> None:
        assert self._local_track is not None
        await self._started.wait()
        while self._transport is not None:
            try:
                frame = await self._local_track.recv()
            except MediaStreamError:
                return
            if self._remote_address is None or self._transport is None:
                continue
            payloads, timestamp = self._encoder.encode(cast(Frame, frame))
            if not payloads:
                continue  # Resampler is buffering.
            for i, payload in enumerate(payloads):
                packet = RtpPacket(
                    payload_type=self._payload_type,
                    marker=0,
                    sequence_number=self._sequence_number,
                    timestamp=(self._timestamp_offset + timestamp + i * SAMPLES_PER_PACKET) % 2**32,
                    ssrc=self._ssrc,
                    payload=payload,
                )
                self._transport.sendto(packet.serialize(), self._remote_address)
                self._sequence_number = (self._sequence_number + 1) % 2**16
