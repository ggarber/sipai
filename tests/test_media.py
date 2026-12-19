import pytest
from aiortc import RTCSessionDescription

from sipai import RTPPeerConnection
from sipai.sdp import parse_audio


def offer(payload_types: str, host: str = "10.0.0.1", port: int = 4000) -> RTCSessionDescription:
    sdp = f"v=0\r\nc=IN IP4 {host}\r\nm=audio {port} RTP/AVP {payload_types}\r\n"
    return RTCSessionDescription(sdp=sdp, type="offer")


@pytest.fixture
async def pc():
    pc = RTPPeerConnection(public_ip="192.0.2.1", bind_host="127.0.0.1")
    yield pc
    await pc.close()


async def test_offer_lists_pcmu_and_pcma(pc):
    audio = parse_audio((await pc.createOffer()).sdp)
    assert audio is not None
    assert (audio.host, audio.port, audio.payload_types) == ("192.0.2.1", pc.local_port, [0, 8])


async def test_answer_uses_first_supported_codec_in_offer(pc):
    await pc.setRemoteDescription(offer("101 8 0"))
    audio = parse_audio((await pc.createAnswer()).sdp)
    assert audio is not None
    assert audio.payload_types == [8]
    assert pc.payload_type == 8


@pytest.mark.parametrize("sdp", ["101 9", ""])
async def test_offer_without_supported_codec_is_rejected(pc, sdp):
    with pytest.raises(ValueError):
        await pc.setRemoteDescription(offer(sdp) if sdp else RTCSessionDescription(sdp="v=0\r\n", type="offer"))


async def test_state_and_close(pc):
    states = []
    pc.on("connectionstatechange", lambda: states.append(pc.connectionState))
    await pc.setLocalDescription(await pc.createOffer())
    assert pc.connectionState == "new"
    await pc.close()
    await pc.close()  # idempotent
    assert states == ["closed"]
    with pytest.raises(RuntimeError):
        _ = pc.local_port


async def test_port_range(pc):
    other = RTPPeerConnection(public_ip="192.0.2.1", bind_host="127.0.0.1", port_range=(41000, 41010))
    assert 41000 <= other.local_port <= 41010
    await other.close()
