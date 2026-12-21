"""SIP user agent server: accepts incoming calls over TCP and hands them to your code.

The server handles SIP signaling only. Your ``on_invite`` hook decides whether to
answer each call and produces the SDP answer, usually by creating a
:class:`sipai.RTPPeerConnection` (or any other media stack) for the call.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sipai.message import (
    FramingError,
    SIPError,
    SIPMessage,
    add_tag,
    extract_uri,
    get_tag,
    new_branch,
    new_tag,
    read_message,
)
from sipai.network import get_local_ip

logger = logging.getLogger(__name__)
#: Logs every SIP message sent and received at DEBUG level.
wire_logger = logging.getLogger("sipai.wire")

ALLOW = "INVITE, ACK, CANCEL, BYE, OPTIONS"
#: Methods sipai knows but does not handle: answered with 405 instead of 501.
UNSUPPORTED_METHODS = {"REGISTER", "SUBSCRIBE", "NOTIFY", "REFER", "MESSAGE", "INFO", "PRACK", "UPDATE", "PUBLISH"}
#: Option tags accepted in Require. Both need nothing from this server: without Session-Expires in the 2xx
#: a session does not expire, and refreshing re-INVITEs are answered anyway (RFC 4028); and the server sends
#: no provisional responses other than 100, so none has to be sent reliably (RFC 3262).
SUPPORTED_OPTIONS = {"timer", "100rel"}
URI_SCHEMES = {"sip", "sips", "tel"}
SINGLE_HEADERS = ("From", "To", "Call-ID", "CSeq", "Max-Forwards")

_TOKEN = r"[\w!%'*+\-.`~]+"
_VIA = re.compile(
    rf"SIP\s*/\s*2\.0\s*/\s*{_TOKEN}\s+(?:\[[0-9A-Fa-f:.]+\]|[\w\-.]+)(?:\s*:\s*\d+)?"
    rf"(?:\s*;\s*{_TOKEN}(?:\s*=\s*(?:\"[^\"]*\"|[^\s;,\"]+))?)*"
)
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):")


def _valid_address(value: str) -> bool:
    """Whether a From or To value has balanced quotes and at most one ``<...>``."""
    quoted = escaped = False
    outside = ""
    for char in value:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        else:
            outside += char
    opening, closing = outside.count("<"), outside.count(">")
    return not quoted and opening == closing <= 1 and (not opening or outside.index("<") < outside.index(">"))


def _check_request(request: SIPMessage) -> SIPError | None:
    """Return the error to answer a request with, or ``None`` if the server can handle it."""
    if request.version != "2.0":
        return SIPError(505)
    for name in ("From", "To", "Call-ID", "CSeq"):
        if not request.get(name):
            return SIPError(400, f"Missing {name}")
    for name in SINGLE_HEADERS:
        if len(request.get_all(name)) > 1:
            return SIPError(400, f"Multiple {name} Values")
    uri = request.uri
    scheme = _SCHEME.match(uri or "")
    if uri is None or scheme is None or re.search(r"[<>\"]", uri):
        return SIPError(400, "Malformed Request-URI")
    cseq = re.fullmatch(r"(\d+)\s+(\S+)", request.get("CSeq") or "")
    if cseq is None or int(cseq.group(1)) >= 2**32:
        return SIPError(400, "Malformed CSeq")
    if not all(_VIA.fullmatch(via) for via in request.get_all("Via")):
        return SIPError(400, "Malformed Via")
    for name in ("From", "To"):
        if not _valid_address(request.get(name) or ""):
            return SIPError(400, f"Malformed {name}")
    method = request.method or ""
    if method not in ALLOW.split(", "):
        return SIPError(405) if method in UNSUPPORTED_METHODS else SIPError(501)
    if cseq.group(2) != method:
        return SIPError(400, "CSeq Method Mismatch")
    if scheme.group(1).lower() not in URI_SCHEMES:
        return SIPError(416)
    return None


def _unsupported_options(request: SIPMessage) -> list[str]:
    """Return the option tags in Require that the server does not support."""
    tags = [tag.strip() for value in request.get_all("Require") for tag in value.split(",")]
    return [tag for tag in tags if tag and tag.lower() not in SUPPORTED_OPTIONS]


def _accepts_sdp(request: SIPMessage) -> bool:
    """Whether the Accept header, if any, allows an SDP body in the response."""
    values = request.get_all("Accept")
    if not values:
        return True
    types = {t.split(";", 1)[0].strip().lower() for value in values for t in value.split(",")}
    return bool(types & {"application/sdp", "application/*", "*/*"})


class CallState(enum.Enum):
    """Lifecycle of a :class:`Call`."""

    RINGING = "ringing"
    """INVITE received; ``on_invite`` has not finished."""
    ANSWERED = "answered"
    """200 OK sent; media is flowing."""
    ENDED = "ended"
    """Hung up, cancelled or rejected."""


@dataclass(eq=False)
class Call:
    """An incoming call (a SIP dialog on the server side).

    Attributes:
        request: The initial INVITE.
        remote_addr: ``(host, port)`` of the TCP peer that sent the INVITE.
        local_tag: The To tag the server added for this dialog.
        state: Current state.
        end_reason: Why the call ended: ``remote`` (BYE received), ``local`` (:meth:`SIPServer.hangup`),
            ``cancelled`` (CANCEL or BYE before answer), ``rejected`` or ``shutdown``.
        answer: The SDP answer sent in the 200 OK.
        data: Free slot for your own per-call state, such as a media session.
        created_at: When the INVITE arrived (UTC).
    """

    request: SIPMessage
    remote_addr: tuple[str, int] | None
    local_tag: str = field(default_factory=new_tag)
    state: CallState = CallState.RINGING
    end_reason: str | None = None
    answer: str | None = None
    data: Any = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    _writer: asyncio.StreamWriter | None = field(default=None, repr=False)
    _local_cseq: int = field(default=0, repr=False)

    @property
    def call_id(self) -> str:
        """The SIP Call-ID."""
        return self.request.call_id or ""

    @property
    def uri(self) -> str:
        """The Request-URI of the INVITE: who is being called."""
        return self.request.uri or ""

    @property
    def from_uri(self) -> str:
        """The caller's URI, from the From header."""
        return extract_uri(self.request.get("From", "") or "")

    @property
    def to_uri(self) -> str:
        """The callee's URI, from the To header."""
        return extract_uri(self.request.get("To", "") or "")

    @property
    def offer(self) -> str:
        """The SDP offer in the INVITE body."""
        return self.request.body.decode("utf-8", errors="replace")

    @property
    def headers(self) -> dict[str, str | list[str]]:
        """The INVITE headers, with a list for each header that appears more than once."""
        return self.request.to_dict()


#: ``on_invite(call)`` returns the SDP answer to accept the call, ``None`` to reject it with
#: 503, or raises :class:`SIPError` to reject it with another status.
OnInvite = Callable[[Call], Awaitable[str | None]]
#: ``on_hangup(call)`` releases the resources of an answered call. Called once per call.
OnHangup = Callable[[Call], Awaitable[None]]


class SIPServer:
    """Accept incoming SIP calls over TCP.

    The server answers INVITE, CANCEL, BYE, ACK and OPTIONS, sends ``100 Trying`` straight
    away and calls ``on_invite`` to answer each call. When an answered call ends, whichever
    side ends it, ``on_hangup`` is called exactly once.

    Example:
        ```python
        async def on_invite(call: Call) -> str:
            pc = RTPPeerConnection(public_ip=server.public_host)
            pc.on("track", pc.addTrack)  # echo the caller's audio
            await pc.setRemoteDescription(RTCSessionDescription(sdp=call.offer, type="offer"))
            await pc.setLocalDescription(await pc.createAnswer())
            call.data = pc
            return pc.localDescription.sdp

        async def on_hangup(call: Call) -> None:
            await call.data.close()

        server = SIPServer(on_invite, on_hangup, port=5060)
        await server.start()
        ```
    """

    def __init__(
        self,
        on_invite: OnInvite,
        on_hangup: OnHangup | None = None,
        *,
        host: str = "0.0.0.0",
        port: int = 5060,
        public_host: str | None = None,
        user_agent: str = "sipai",
    ) -> None:
        """Configure the server. Nothing is bound until :meth:`bind` or :meth:`start`.

        Args:
            on_invite: Called for each new call; see :data:`OnInvite`.
            on_hangup: Called when an answered call ends; see :data:`OnHangup`.
            host: Address to listen on.
            port: TCP port to listen on. ``0`` picks a free port; read it from :attr:`port`.
            public_host: Address advertised in Contact and Via headers. Defaults to ``host``,
                or the local IP address when ``host`` is ``0.0.0.0``.
            user_agent: Value of the Server and User-Agent headers.
        """
        self.on_invite = on_invite
        self.on_hangup = on_hangup
        self.host = host
        self.public_host = public_host or (host if host not in ("", "0.0.0.0") else get_local_ip())
        self.user_agent = user_agent
        self.calls: dict[str, Call] = {}
        self._port = port
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        """The TCP port, or the bound port once listening if ``port=0`` was given."""
        if self._server is not None and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self._port

    async def bind(self) -> None:
        """Start listening. Returns once the socket is bound."""
        self._server = await asyncio.start_server(self._handle_connection, self.host, self._port)
        logger.info("SIP server listening on %s:%d (TCP), contact %s", self.host, self.port, self.public_host)

    async def start(self) -> None:
        """Listen (binding first if needed) and serve until :meth:`stop` is called."""
        if self._server is None:
            await self.bind()
        assert self._server is not None
        with contextlib.suppress(asyncio.CancelledError):
            await self._server.serve_forever()

    async def stop(self) -> None:
        """Hang up the active calls and stop listening."""
        for call in list(self.calls.values()):
            if call.state is CallState.ANSWERED:
                await self.hangup(call, reason="shutdown")
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        logger.info("SIP server stopped")

    async def __aenter__(self) -> SIPServer:
        """Bind on entering an ``async with`` block."""
        await self.bind()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Stop on leaving an ``async with`` block."""
        await self.stop()

    async def hangup(self, call: Call, *, reason: str = "local") -> None:
        """End an answered call from the server side by sending BYE.

        Does nothing if the call is not answered. To refuse a ringing call, raise
        :class:`SIPError` from ``on_invite`` instead.

        Args:
            call: The call to end.
            reason: Stored in :attr:`Call.end_reason`.
        """
        if call.state is not CallState.ANSWERED:
            return
        if call._writer is not None:
            await self._send(call._writer, self._build_bye(call))
        await self._end(call, reason)

    # -- connection handling -------------------------------------------------------------

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        addr = writer.get_extra_info("peername")
        logger.info("SIP connection from %s", addr)
        try:
            while True:
                try:
                    message = await read_message(reader)
                except FramingError as e:
                    # The stream cannot be read any further: answer the request if possible, then close.
                    logger.warning("Dropping SIP connection from %s: %s", addr, e)
                    request = e.message
                    if request is not None and request.is_request and request.method != "ACK" and request.get("Via"):
                        await self._send(writer, self._response(request, 400))
                    break
                except ValueError as e:
                    logger.warning("Ignoring malformed SIP message from %s: %s", addr, e)
                    continue
                if message is None:
                    break
                wire_logger.debug("<<< %s\n%s", addr, message)
                if message.is_request:
                    # Requests run concurrently so a slow on_invite does not block CANCEL or BYE.
                    task = asyncio.ensure_future(self._handle_request(message, writer, addr))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                else:
                    logger.debug("SIP response %s for %s", message.start_line, message.call_id)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            logger.info("SIP connection from %s closed", addr)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _handle_request(
        self, request: SIPMessage, writer: asyncio.StreamWriter, addr: tuple[str, int] | None
    ) -> None:
        method = request.method or ""
        if method == "ACK" or not request.get("Via"):
            return  # No response is ever sent to an ACK, and without Via there is nowhere to send one.
        handlers = {
            "INVITE": self._on_invite_request,
            "CANCEL": self._on_cancel_request,
            "BYE": self._on_bye_request,
        }
        try:
            error = _check_request(request)
            if error is not None:
                headers = [("Allow", ALLOW)] if error.status in (405, 501) else []
                await self._send(writer, self._response(request, error.status, error.reason, headers=headers))
            elif method != "CANCEL" and (unsupported := _unsupported_options(request)):
                headers = [("Unsupported", ", ".join(unsupported))]
                await self._send(writer, self._response(request, 420, headers=headers))
            elif method in handlers:
                await handlers[method](request, writer, addr)
            else:
                headers = [("Allow", ALLOW), ("Accept", "application/sdp")]
                await self._send(writer, self._response(request, 200, headers=headers))
        except Exception:
            logger.exception("Error handling SIP %s", method)

    async def _on_invite_request(
        self, request: SIPMessage, writer: asyncio.StreamWriter, addr: tuple[str, int] | None
    ) -> None:
        call_id = request.call_id or ""
        existing = self.calls.get(call_id)
        to_tag = get_tag(request.get("To", "") or "")
        if to_tag is not None:
            if existing is None or to_tag != existing.local_tag or existing.state is not CallState.ANSWERED:
                await self._send(writer, self._response(request, 481))
            else:
                # Re-INVITE (session refresh, hold...): keep the current media session.
                await self._send(writer, self._answer_response(request, existing))
            return
        if existing is not None:
            return  # Retransmission of an INVITE still being answered.
        content_type = (request.get("Content-Type") or "application/sdp").split(";", 1)[0].strip().lower()
        if request.body and content_type != "application/sdp":
            await self._send(writer, self._response(request, 415, headers=[("Accept", "application/sdp")]))
            return
        if not _accepts_sdp(request):
            await self._send(writer, self._response(request, 406))
            return
        if not request.body:
            await self._send(writer, self._response(request, 488, "SDP Offer Required"))
            return

        call = Call(request=request, remote_addr=addr, _writer=writer)
        self.calls[call_id] = call
        await self._send(writer, self._response(request, 100))
        logger.info("Incoming call %s from %s to %s", call_id, call.from_uri, call.uri)

        try:
            answer = await self.on_invite(call)
            status, reason = (200, None) if answer else (503, None)
        except SIPError as e:
            answer, status, reason = None, e.status, e.reason
        except Exception:
            logger.exception("on_invite failed for call %s", call_id)
            answer, status, reason = None, 500, None

        if call.state is CallState.ENDED:
            # Cancelled while on_invite ran: 487 was already sent, release what on_invite set up.
            if answer and self.on_hangup:
                await self._run_on_hangup(call)
            return
        if not answer:
            await self._send(writer, self._response(request, status, reason, to_tag=call.local_tag))
            await self._end(call, "rejected")
            logger.info("Rejected call %s with %d", call_id, status)
            return
        call.answer = answer
        call.state = CallState.ANSWERED
        await self._send(writer, self._answer_response(request, call))
        logger.info("Answered call %s (%d active)", call_id, len(self.calls))

    async def _on_cancel_request(
        self, request: SIPMessage, writer: asyncio.StreamWriter, addr: tuple[str, int] | None
    ) -> None:
        call = self.calls.get(request.call_id or "")
        if call is None:
            await self._send(writer, self._response(request, 481))
            return
        await self._send(writer, self._response(request, 200, to_tag=call.local_tag))
        await self._cancel(call)

    async def _on_bye_request(
        self, request: SIPMessage, writer: asyncio.StreamWriter, addr: tuple[str, int] | None
    ) -> None:
        call = self.calls.get(request.call_id or "")
        if call is None:
            await self._send(writer, self._response(request, 481))
            return
        await self._send(writer, self._response(request, 200))
        if call.state is CallState.RINGING:
            await self._cancel(call)
        else:
            logger.info("Call %s hung up by the remote party", call.call_id)
            await self._end(call, "remote")

    # -- helpers ---------------------------------------------------------------------------

    async def _cancel(self, call: Call) -> None:
        """End a ringing call: answer its INVITE with 487."""
        if call.state is not CallState.RINGING:
            return
        await self._end(call, "cancelled")
        if call._writer is not None:
            await self._send(call._writer, self._response(call.request, 487, to_tag=call.local_tag))
        logger.info("Call %s cancelled", call.call_id)

    async def _end(self, call: Call, reason: str) -> None:
        if call.state is CallState.ENDED:
            return
        was_answered = call.state is CallState.ANSWERED
        call.state = CallState.ENDED
        call.end_reason = reason
        self.calls.pop(call.call_id, None)
        if was_answered:
            await self._run_on_hangup(call)

    async def _run_on_hangup(self, call: Call) -> None:
        if self.on_hangup is None:
            return
        try:
            await self.on_hangup(call)
        except Exception:
            logger.exception("on_hangup failed for call %s", call.call_id)

    def _contact(self) -> str:
        return f"<sip:{self.public_host}:{self.port};transport=tcp>"

    def _response(
        self,
        request: SIPMessage,
        status: int,
        reason: str | None = None,
        *,
        to_tag: str | None = None,
        headers: list[tuple[str, str]] | None = None,
        body: bytes = b"",
    ) -> SIPMessage:
        response_headers = [("Via", via) for via in request.get_all("Via")]
        for name in ("From", "To", "Call-ID", "CSeq"):
            value = request.get(name)
            if value is not None:
                if name == "To" and status > 100:
                    value = add_tag(value, to_tag or new_tag())  # RFC 3261 section 8.2.6.2.
                response_headers.append((name, value))
        response_headers += headers or []
        response_headers.append(("Server", self.user_agent))
        return SIPMessage.response(status, reason, response_headers, body)

    def _answer_response(self, request: SIPMessage, call: Call) -> SIPMessage:
        headers = [("Record-Route", rr) for rr in request.get_all("Record-Route")]
        headers += [("Contact", self._contact()), ("Allow", ALLOW), ("Content-Type", "application/sdp")]
        body = (call.answer or "").encode()
        return self._response(request, 200, to_tag=call.local_tag, headers=headers, body=body)

    def _build_bye(self, call: Call) -> SIPMessage:
        invite = call.request
        call._local_cseq += 1
        target = extract_uri(invite.get("Contact") or invite.get("From", "") or "")
        headers = [
            ("Via", f"SIP/2.0/TCP {self.public_host}:{self.port};branch={new_branch()}"),
            ("Max-Forwards", "70"),
            *(("Route", rr) for rr in invite.get_all("Record-Route")),
            ("From", add_tag(invite.get("To", "") or "", call.local_tag)),
            ("To", invite.get("From", "") or ""),
            ("Call-ID", call.call_id),
            ("CSeq", f"{call._local_cseq} BYE"),
            ("User-Agent", self.user_agent),
        ]
        return SIPMessage.request("BYE", target, headers)

    async def _send(self, writer: asyncio.StreamWriter, message: SIPMessage) -> None:
        if writer.is_closing():
            logger.warning("Cannot send %s: connection closed", message.start_line)
            return
        wire_logger.debug(">>> %s\n%s", writer.get_extra_info("peername"), message)
        try:
            writer.write(message.serialize())
            await writer.drain()
        except ConnectionError as e:
            logger.warning("Cannot send %s: %s", message.start_line, e)
