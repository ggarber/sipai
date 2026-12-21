"""SIP user agent client: places outgoing calls over TCP.

Useful for testing a :class:`sipai.SIPServer` and for calling SIP endpoints that
accept TCP directly (for example a PBX or a SIP trunk that does not require
digest authentication).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterable

from sipai.message import (
    FramingError,
    SIPError,
    SIPMessage,
    extract_uri,
    new_branch,
    new_call_id,
    new_tag,
    read_message,
)

logger = logging.getLogger(__name__)
wire_logger = logging.getLogger("sipai.wire")


class SIPClient:
    """Place one call at a time over a TCP connection.

    Example:
        ```python
        async with SIPClient("127.0.0.1", 5060) as client:
            answer_sdp = await client.call("sip:agent@127.0.0.1", offer_sdp)
            ...
            await client.hangup()
        ```

    Attributes:
        hung_up: Set when the call ends, by either side.
    """

    def __init__(self, host: str, port: int = 5060, *, user_agent: str = "sipai") -> None:
        """Configure the client. Nothing is sent until :meth:`connect`.

        Args:
            host: SIP server address.
            port: SIP server TCP port.
            user_agent: Value of the User-Agent header.
        """
        self.host = host
        self.port = port
        self.user_agent = user_agent
        self.hung_up = asyncio.Event()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._responses: asyncio.Queue[SIPMessage] = asyncio.Queue()
        self._local = ("127.0.0.1", 0)
        self._dialog: dict[str, str] | None = None
        self._dialog_routes: list[str] = []
        self._cseq = 0

    async def connect(self) -> None:
        """Open the TCP connection."""
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        self._local = self._writer.get_extra_info("sockname")[:2]
        self._read_task = asyncio.ensure_future(self._read_loop())

    async def close(self) -> None:
        """Hang up any active call and close the connection."""
        if self._dialog is not None and not self.hung_up.is_set():
            with contextlib.suppress(Exception):
                await self.hangup()
        if self._read_task is not None:
            self._read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._read_task
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
            self._writer = None

    async def __aenter__(self) -> SIPClient:
        """Connect on entering an ``async with`` block."""
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close on leaving an ``async with`` block."""
        await self.close()

    async def call(
        self,
        uri: str,
        offer: str,
        *,
        from_uri: str | None = None,
        headers: Iterable[tuple[str, str]] = (),
        timeout: float = 30.0,
    ) -> str:
        """Send an INVITE and wait until the call is answered.

        Args:
            uri: Who to call, e.g. ``sip:agent@example.com``.
            offer: SDP offer.
            from_uri: Caller URI. Defaults to ``sip:sipai@<local address>``.
            headers: Extra headers for the INVITE, e.g. ``[("X-Customer-Id", "42")]``.
            timeout: Seconds to wait for a final response.

        Returns:
            The SDP answer.

        Raises:
            SIPError: The call was rejected.
            TimeoutError: No final response in time.
        """
        local = f"{self._local[0]}:{self._local[1]}"
        from_header = f"<{from_uri or f'sip:sipai@{local}'}>;tag={new_tag()}"
        call_id = new_call_id(self._local[0])
        self._cseq += 1
        branch = new_branch()
        invite = SIPMessage.request(
            "INVITE",
            uri,
            [
                ("Via", f"SIP/2.0/TCP {local};branch={branch}"),
                ("Max-Forwards", "70"),
                ("From", from_header),
                ("To", f"<{uri}>"),
                ("Call-ID", call_id),
                ("CSeq", f"{self._cseq} INVITE"),
                ("Contact", f"<sip:sipai@{local};transport=tcp>"),
                ("User-Agent", self.user_agent),
                ("Content-Type", "application/sdp"),
                *headers,
            ],
            offer.encode(),
        )
        self.hung_up.clear()
        await self._send(invite)

        async with asyncio.timeout(timeout):
            while True:
                response = await self._responses.get()
                if response.call_id != call_id or response.cseq != (self._cseq, "INVITE"):
                    continue
                status = response.status_code or 0
                if status < 200:
                    continue
                break

        to_header = response.get("To", "") or ""
        target = extract_uri(response.get("Contact") or uri)
        routes = list(reversed(response.get_all("Record-Route")))
        if status >= 300:
            # Non-2xx ACK is part of the INVITE transaction: same branch and Request-URI.
            await self._send(self._ack(uri, branch, from_header, to_header, call_id, []))
            raise SIPError(status, response.reason)

        self._dialog = {"from": from_header, "to": to_header, "call_id": call_id, "target": target}
        self._dialog_routes = routes
        await self._send(self._ack(target, new_branch(), from_header, to_header, call_id, routes))
        return response.body.decode("utf-8", errors="replace")

    async def hangup(self, timeout: float = 5.0) -> None:
        """Send BYE for the active call and wait for the response.

        Args:
            timeout: Seconds to wait for the response to BYE.
        """
        dialog = self._dialog
        if dialog is None or self.hung_up.is_set():
            return
        self.hung_up.set()
        self._cseq += 1
        bye = SIPMessage.request(
            "BYE",
            dialog["target"],
            [
                ("Via", f"SIP/2.0/TCP {self._local[0]}:{self._local[1]};branch={new_branch()}"),
                ("Max-Forwards", "70"),
                *(("Route", r) for r in self._dialog_routes),
                ("From", dialog["from"]),
                ("To", dialog["to"]),
                ("Call-ID", dialog["call_id"]),
                ("CSeq", f"{self._cseq} BYE"),
                ("User-Agent", self.user_agent),
            ],
        )
        await self._send(bye)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout):
                while (await self._responses.get()).cseq != (self._cseq, "BYE"):
                    pass
        self._dialog = None

    def _ack(
        self, uri: str, branch: str, from_header: str, to_header: str, call_id: str, routes: list[str]
    ) -> SIPMessage:
        return SIPMessage.request(
            "ACK",
            uri,
            [
                ("Via", f"SIP/2.0/TCP {self._local[0]}:{self._local[1]};branch={branch}"),
                ("Max-Forwards", "70"),
                *(("Route", r) for r in routes),
                ("From", from_header),
                ("To", to_header),
                ("Call-ID", call_id),
                ("CSeq", f"{self._cseq} ACK"),
            ],
        )

    async def _read_loop(self) -> None:
        assert self._reader is not None
        while True:
            try:
                message = await read_message(self._reader)
            except (FramingError, ConnectionError) as e:
                logger.warning("SIP connection error: %s", e)
                message = None
            except ValueError as e:
                logger.warning("Ignoring malformed SIP message: %s", e)
                continue
            if message is None:
                self.hung_up.set()
                return
            wire_logger.debug("<<< %s:%d\n%s", self.host, self.port, message)
            if not message.is_request:
                self._responses.put_nowait(message)
            elif message.method == "BYE":
                await self._send(self._response(message, 200))
                if self._dialog is not None and message.call_id == self._dialog["call_id"]:
                    logger.info("Call hung up by the remote party")
                    self._dialog = None
                    self.hung_up.set()
            elif message.method != "ACK":
                await self._send(self._response(message, 501))

    @staticmethod
    def _response(request: SIPMessage, status: int) -> SIPMessage:
        headers = [("Via", v) for v in request.get_all("Via")]
        headers += [(h, request.get(h, "") or "") for h in ("From", "To", "Call-ID", "CSeq")]
        return SIPMessage.response(status, headers=headers)

    async def _send(self, message: SIPMessage) -> None:
        if self._writer is None:
            raise ConnectionError("not connected")
        wire_logger.debug(">>> %s:%d\n%s", self.host, self.port, message)
        self._writer.write(message.serialize())
        await self._writer.drain()
