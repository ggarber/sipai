"""sipai: a small asyncio SIP stack for connecting phone calls to AI agents.

The main pieces are:

- :class:`SIPServer` accepts incoming calls and passes each one to your ``on_invite`` hook.
- :class:`SIPClient` places outgoing calls.
- :class:`RTPPeerConnection` carries a call's G.711 audio and has the same interface as
  aiortc's ``RTCPeerConnection``, so code written for WebRTC can handle phone calls too.
"""

from sipai.client import SIPClient
from sipai.media import RTPAudioTrack, RTPPeerConnection
from sipai.message import SIPError, SIPMessage
from sipai.server import Call, CallState, OnHangup, OnInvite, SIPServer

__all__ = [
    "Call",
    "CallState",
    "OnHangup",
    "OnInvite",
    "RTPAudioTrack",
    "RTPPeerConnection",
    "SIPClient",
    "SIPError",
    "SIPMessage",
    "SIPServer",
]

__version__ = "0.1.0"
