"""SIP message parsing, serialization and stream framing (RFC 3261)."""

from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field

SIP_VERSION = "SIP/2.0"

#: Compact header forms (RFC 3261 section 7.3.3) and their full names.
COMPACT_HEADERS = {
    "i": "Call-ID",
    "m": "Contact",
    "e": "Content-Encoding",
    "l": "Content-Length",
    "c": "Content-Type",
    "f": "From",
    "s": "Subject",
    "k": "Supported",
    "t": "To",
    "v": "Via",
}

#: Reason phrases for the status codes sipai sends.
REASONS = {
    100: "Trying",
    180: "Ringing",
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    480: "Temporarily Unavailable",
    481: "Call/Transaction Does Not Exist",
    405: "Method Not Allowed",
    406: "Not Acceptable",
    415: "Unsupported Media Type",
    416: "Unsupported URI Scheme",
    420: "Bad Extension",
    486: "Busy Here",
    487: "Request Terminated",
    488: "Not Acceptable Here",
    500: "Server Internal Error",
    501: "Not Implemented",
    503: "Service Unavailable",
    505: "Version Not Supported",
    603: "Decline",
}

MAX_MESSAGE_SIZE = 64 * 1024


class SIPError(Exception):
    """A SIP failure with a status code.

    Raise it from an ``on_invite`` handler to reject a call with that status.

    Attributes:
        status: SIP status code, e.g. 486.
        reason: Reason phrase.
    """

    def __init__(self, status: int, reason: str | None = None) -> None:
        """Create the error.

        Args:
            status: SIP status code.
            reason: Reason phrase. Defaults to the standard phrase for ``status``.
        """
        self.status = status
        self.reason = reason or REASONS.get(status, "Error")
        super().__init__(f"{status} {self.reason}")


class FramingError(ValueError):
    """A message whose length cannot be determined, so the rest of the stream cannot be read.

    Attributes:
        message: The message headers, if they could be parsed, so a request can still be answered.
    """

    def __init__(self, reason: str, message: SIPMessage | None = None) -> None:
        """Create the error.

        Args:
            reason: What is wrong.
            message: The parsed headers, without the body.
        """
        super().__init__(reason)
        self.message = message


_REQUEST_LINE = re.compile(r"(\S+)\s+(.*?)\s+SIP/(\d+\.\d+)\s*")


def _canonical(name: str) -> str:
    name = name.strip()
    return COMPACT_HEADERS.get(name.lower(), name) if len(name) == 1 else name


@dataclass
class SIPMessage:
    """A SIP request or response.

    Header lookups are case-insensitive and compact forms are expanded on parse.

    Attributes:
        start_line: Request line (``INVITE sip:bob@example.com SIP/2.0``) or status line.
        headers: Header ``(name, value)`` pairs in order. Content-Length is computed on serialization.
        body: Message body.
    """

    start_line: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    @classmethod
    def request(cls, method: str, uri: str, headers: Iterable[tuple[str, str]] = (), body: bytes = b"") -> SIPMessage:
        """Build a request.

        Args:
            method: SIP method, e.g. ``INVITE``.
            uri: Request-URI.
            headers: Headers in order.
            body: Message body.
        """
        return cls(f"{method} {uri} {SIP_VERSION}", list(headers), body)

    @classmethod
    def response(
        cls, status: int, reason: str | None = None, headers: Iterable[tuple[str, str]] = (), body: bytes = b""
    ) -> SIPMessage:
        """Build a response.

        Args:
            status: Status code.
            reason: Reason phrase. Defaults to the standard phrase for ``status``.
            headers: Headers in order.
            body: Message body.
        """
        return cls(f"{SIP_VERSION} {status} {reason or REASONS.get(status, '')}", list(headers), body)

    @classmethod
    def parse(cls, data: bytes) -> SIPMessage:
        """Parse a complete message (headers and body).

        Folded header lines are unfolded and comma-separated Via values are split.

        Args:
            data: Raw message bytes.

        Raises:
            ValueError: The message is malformed.
        """
        head, sep, body = data.partition(b"\r\n\r\n")
        lines = head.decode("utf-8", errors="replace").split("\r\n")
        while lines and not lines[0]:
            lines.pop(0)  # Tolerate leading CRLFs (RFC 3261 section 7.5).
        if not lines:
            raise ValueError("empty message")
        start_line = lines[0].strip()
        unfolded: list[str] = []
        for line in lines[1:]:
            if line[:1] in (" ", "\t") and unfolded:
                unfolded[-1] = f"{unfolded[-1].rstrip()} {line.strip()}"
            else:
                unfolded.append(line)
        headers: list[tuple[str, str]] = []
        for line in unfolded:
            name, colon, value = line.partition(":")
            if not colon:
                raise ValueError(f"malformed header line: {line!r}")
            name = _canonical(name)
            if name.lower() == "via":
                headers += [(name, v.strip()) for v in value.split(",") if v.strip()]
            else:
                headers.append((name, value.strip()))
        message = cls(start_line, headers, body if sep else b"")
        if not message.is_request and message.status_code is None:
            raise ValueError(f"malformed start line: {start_line!r}")
        return message

    @property
    def is_request(self) -> bool:
        """Whether this is a request (not a response), of any SIP version."""
        return not self.start_line.startswith("SIP/") and _REQUEST_LINE.fullmatch(self.start_line) is not None

    @property
    def method(self) -> str | None:
        """The request method, or ``None`` for a response."""
        match = _REQUEST_LINE.fullmatch(self.start_line)
        return match.group(1) if match and self.is_request else None

    @property
    def uri(self) -> str | None:
        """The Request-URI, or ``None`` for a response or a Request-URI that contains whitespace."""
        match = _REQUEST_LINE.fullmatch(self.start_line)
        if not match or not self.is_request or re.search(r"\s", match.group(2)):
            return None
        return match.group(2)

    @property
    def version(self) -> str | None:
        """The SIP version of a request, such as ``2.0``, or ``None`` for a response."""
        match = _REQUEST_LINE.fullmatch(self.start_line)
        return match.group(3) if match and self.is_request else None

    @property
    def status_code(self) -> int | None:
        """The status code, or ``None`` for a request."""
        parts = self.start_line.split(" ", 2)
        if parts[0] != SIP_VERSION or len(parts) < 2 or not parts[1].isdigit():
            return None
        return int(parts[1])

    @property
    def reason(self) -> str | None:
        """The reason phrase, or ``None`` for a request."""
        parts = self.start_line.split(" ", 2)
        return parts[2] if self.status_code is not None and len(parts) == 3 else None

    @property
    def call_id(self) -> str | None:
        """The Call-ID header."""
        return self.get("Call-ID")

    @property
    def cseq(self) -> tuple[int, str] | None:
        """The CSeq header as ``(number, method)``."""
        value = self.get("CSeq")
        if not value:
            return None
        number, _, method = value.partition(" ")
        return (int(number), method.strip()) if number.isdigit() else None

    def get(self, name: str, default: str | None = None) -> str | None:
        """Return the first value of a header, matched case-insensitively."""
        values = self.get_all(name)
        return values[0] if values else default

    def get_all(self, name: str) -> list[str]:
        """Return every value of a header, in order."""
        key = _canonical(name).lower()
        return [v for n, v in self.headers if n.lower() == key]

    def to_dict(self) -> dict[str, str | list[str]]:
        """Return the headers as a dict, with a list for each header that appears more than once."""
        result: dict[str, str | list[str]] = {}
        for name, value in self.headers:
            existing = result.get(name)
            if existing is None:
                result[name] = value
            elif isinstance(existing, list):
                existing.append(value)
            else:
                result[name] = [existing, value]
        return result

    def serialize(self) -> bytes:
        """Serialize the message, setting Content-Length from the body."""
        lines = [self.start_line]
        lines += [f"{n}: {v}" for n, v in self.headers if n.lower() != "content-length"]
        lines.append(f"Content-Length: {len(self.body)}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + self.body

    def __str__(self) -> str:
        """Return the serialized message as text."""
        return self.serialize().decode("utf-8", errors="replace")


async def read_message(reader: asyncio.StreamReader) -> SIPMessage | None:
    """Read one message from a stream transport, using Content-Length to find the end of the body.

    CRLF keep-alives (RFC 5626) between messages are skipped.

    Args:
        reader: The stream to read from.

    Returns:
        The message, or ``None`` if the peer closed the connection.

    Raises:
        FramingError: The headers are too large, or Content-Length is invalid or larger than
            :data:`MAX_MESSAGE_SIZE`. The stream cannot be read any further.
        ValueError: The message is malformed. The next message can still be read.
    """
    while True:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:
            return None
        except asyncio.LimitOverrunError as e:
            raise FramingError("SIP headers too large") from e
        if head.strip():
            break
    values = re.findall(rb"^(?:content-length|l)[ \t]*:[ \t]*([^\r\n]*?)[ \t]*\r?$", head, re.IGNORECASE | re.MULTILINE)
    if len(set(values)) > 1 or (values and not values[0].isdigit()):
        raise FramingError(f"invalid Content-Length: {values!r}", _parse_head(head))
    length = int(values[0]) if values else 0
    if length > MAX_MESSAGE_SIZE:
        raise FramingError(f"SIP body too large: {length} bytes", _parse_head(head))
    try:
        body = await reader.readexactly(length) if length else b""
    except asyncio.IncompleteReadError:
        return None
    return SIPMessage.parse(head + body)


def _parse_head(head: bytes) -> SIPMessage | None:
    try:
        return SIPMessage.parse(head)
    except ValueError:
        return None


def extract_uri(value: str) -> str:
    """Return the URI from a name-addr header value such as From, To or Contact.

    Example:
        ``"Alice" <sip:alice@example.com>;tag=1`` gives ``sip:alice@example.com``.
    """
    match = re.search(r"<([^>]*)>", value)
    return match.group(1) if match else value.split(";", 1)[0].strip()


def get_tag(value: str) -> str | None:
    """Return the ``tag`` parameter of a From or To header value."""
    params = value.rsplit(">", 1)[-1]
    match = re.search(r";\s*tag\s*=\s*([^;\s]+)", params, re.IGNORECASE)
    return match.group(1) if match else None


def add_tag(value: str, tag: str) -> str:
    """Add a ``tag`` parameter to a From or To header value if it has none.

    The tag is a header parameter, so it goes after the closing ``>``.
    """
    return value if get_tag(value) else f"{value};tag={tag}"


def new_tag() -> str:
    """Return a random From/To tag."""
    return secrets.token_hex(4)


def new_branch() -> str:
    """Return a random RFC 3261 Via branch, starting with the magic cookie."""
    return f"z9hG4bK{secrets.token_hex(8)}"


def new_call_id(host: str) -> str:
    """Return a random Call-ID scoped to ``host``."""
    return f"{secrets.token_hex(12)}@{host}"
