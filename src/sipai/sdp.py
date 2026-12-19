"""Minimal SDP helpers for single-stream G.711 audio sessions."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field

#: Static RTP payload types sipai can send and receive, keyed by payload type.
CODECS: dict[int, str] = {0: "PCMU", 8: "PCMA"}


@dataclass
class AudioDescription:
    """The audio media section of a remote SDP.

    Attributes:
        host: Connection address (``c=`` line) the peer expects RTP on.
        port: RTP port from the ``m=audio`` line.
        payload_types: Payload types offered, in order of preference.
    """

    host: str | None
    port: int
    payload_types: list[int] = field(default_factory=list)


def parse_audio(sdp: str) -> AudioDescription | None:
    """Extract the first audio media section of an SDP.

    Args:
        sdp: SDP text.

    Returns:
        The audio description, or ``None`` if the SDP has no usable ``m=audio`` line.
    """
    session_host: str | None = None
    audio: AudioDescription | None = None
    for raw in sdp.splitlines():
        line = raw.strip()
        if line.startswith("m="):
            if audio is not None:
                break  # Only the first audio section is used.
            parts = line[2:].split()
            if len(parts) >= 3 and parts[0] == "audio" and parts[1].isdigit():
                pts = [int(p) for p in parts[3:] if p.isdigit()]
                audio = AudioDescription(host=session_host, port=int(parts[1]), payload_types=pts)
        elif line.startswith("c="):
            parts = line[2:].split()
            host = parts[2].split("/")[0] if len(parts) >= 3 else None
            if audio is None:
                session_host = host
            else:
                audio.host = host
    return audio


def choose_payload_type(offered: list[int]) -> int | None:
    """Pick the first offered payload type that sipai supports.

    Args:
        offered: Payload types from the remote SDP, in the peer's order of preference.

    Returns:
        The chosen payload type, or ``None`` if none is supported.
    """
    return next((pt for pt in offered if pt in CODECS), None)


def build_audio(host: str, port: int, payload_types: list[int], session_name: str = "sipai") -> str:
    """Build an SDP with one ``sendrecv`` audio stream.

    Args:
        host: IP address the peer should send RTP to.
        port: Local RTP port.
        payload_types: Payload types to list, in order of preference.
        session_name: Value of the ``s=`` line.

    Returns:
        SDP text with CRLF line endings.
    """
    session_id = secrets.randbelow(2**31)
    lines = [
        "v=0",
        f"o=- {session_id} {session_id} IN IP4 {host}",
        f"s={session_name}",
        f"c=IN IP4 {host}",
        "t=0 0",
        f"m=audio {port} RTP/AVP {' '.join(str(pt) for pt in payload_types)}",
        *(f"a=rtpmap:{pt} {CODECS[pt]}/8000" for pt in payload_types),
        "a=ptime:20",
        "a=sendrecv",
    ]
    return "\r\n".join(lines) + "\r\n"
