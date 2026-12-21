"""RFC 4475 SIP torture tests: send each test message to a SIPServer over TCP and check its response.

Each case lists what a user agent server (not a proxy or registrar) should do with the message,
per the RFC's description of the test case. See tests/rfc4475/README.md for where the messages come from.
"""

import asyncio
from pathlib import Path

import pytest

from sipai import Call, SIPServer
from sipai.message import SIPMessage, get_tag, read_message

pytestmark = pytest.mark.integration

MESSAGES = Path(__file__).parent / "rfc4475"
ANSWER = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 4000 RTP/AVP 0\r\n"
OPTIONS = (
    b"OPTIONS sip:probe@127.0.0.1 SIP/2.0\r\n"
    b"Via: SIP/2.0/TCP 127.0.0.1;branch=z9hG4bKprobe\r\n"
    b"From: <sip:probe@127.0.0.1>;tag=probe\r\n"
    b"To: <sip:probe@127.0.0.1>\r\n"
    b"Call-ID: probe\r\n"
    b"CSeq: 1 OPTIONS\r\n"
    b"Content-Length: 0\r\n\r\n"
)
DROP = None  # The server ignores the message and keeps the connection open.
WAIT = "wait"  # The body has not all arrived, so the server waits for more data.

# Final status codes the server should send, in order, keyed by test message name (RFC 4475 section).
CASES: dict[str, list[int] | str | None] = {
    # 3.1.1 Valid messages.
    "wsinv": [481],  # 3.1.1.1: well formed, but the To tag names a dialog that does not exist.
    "intmeth": [501],  # 3.1.1.2: unknown method.
    "esc01": [200],  # 3.1.1.3
    "escnull": [405],  # 3.1.1.4: REGISTER is not supported by a UAS.
    "esc02": [501],  # 3.1.1.5: RE%47IST%45R is an unknown method.
    "lwsdisp": [200],  # 3.1.1.6
    "longreq": [200],  # 3.1.1.7
    "dblreq": [405, 200],  # 3.1.1.8: over a stream, the trailing INVITE is a second message.
    "semiuri": [200],  # 3.1.1.9
    "transports": [200],  # 3.1.1.10
    "mpart01": [405],  # 3.1.1.11: MESSAGE is not supported.
    "unreason": DROP,  # 3.1.1.12: a response that matches no transaction.
    "noreason": DROP,  # 3.1.1.13
    # 3.1.2 Invalid messages.
    "badinv01": [400],  # 3.1.2.1: extraneous separators in Via.
    "clerr": WAIT,  # 3.1.2.2: Content-Length larger than the message.
    "ncl": [400],  # 3.1.2.3: negative Content-Length; the connection is closed.
    "scalar02": [400],  # 3.1.2.4: CSeq above 2**32 - 1.
    "scalarlg": DROP,  # 3.1.2.5
    "quotbal": [400],  # 3.1.2.6: unterminated quoted string.
    "ltgtruri": [400],  # 3.1.2.7: Request-URI in <>.
    "lwsruri": [400],  # 3.1.2.8: LWS inside the Request-URI.
    "lwsstart": [200],  # 3.1.2.9: extra SP in the request line, accepted.
    "trws": [200],  # 3.1.2.10: trailing SP in the request line, accepted.
    "escruri": [200],  # 3.1.2.11: escaped headers in the Request-URI, ignored.
    "baddate": [200],  # 3.1.2.12: Date is not used, so its time zone does not matter.
    "regbadct": [405],  # 3.1.2.13
    "badaspec": [200],  # 3.1.2.14: spaces in the To addr-spec, accepted.
    "baddn": [200],  # 3.1.2.15: unquoted display names, accepted.
    "badvers": [505],  # 3.1.2.16
    "mismatch01": [400],  # 3.1.2.17
    "mismatch02": [501],  # 3.1.2.18
    "bigcode": DROP,  # 3.1.2.19
    # 3.2 Transaction layer.
    "badbranch": [200],  # 3.2.1: the branch is not used to match requests.
    # 3.3 Application layer.
    "insuf": [400],  # 3.3.1
    "unkscm": [416],  # 3.3.2
    "novelsc": [416],  # 3.3.3
    "unksm2": [405],  # 3.3.4
    "bext01": [420],  # 3.3.5
    "invut": [415],  # 3.3.6
    "regaut01": [405],  # 3.3.7
    "multi01": [400],  # 3.3.8
    "mcl01": [400],  # 3.3.9: conflicting Content-Length; the connection is closed.
    "bcast": DROP,  # 3.3.10
    "zeromf": [200],  # 3.3.11: an endpoint ignores Max-Forwards.
    "cparam01": [405],  # 3.3.12
    "cparam02": [405],  # 3.3.13
    "regescrt": [405],  # 3.3.14
    "sdp01": [406],  # 3.3.15
    # 3.4 Backward compatibility.
    "inv2543": [200],  # 3.4.1
}
CLOSES = {"ncl", "mcl01"}


def load(name: str) -> bytes:
    data = (MESSAGES / f"{name}.dat").read_bytes()
    if name == "baddn":
        data += b"\r\n"  # The archived message lacks the empty line that ends its headers.
    if name == "inv2543":
        # The message ostensibly arrived over UDP, where the body runs to the end of the datagram.
        # Content-Length is mandatory over TCP (RFC 3261 section 18.3), so add it.
        head, _, body = data.partition(b"\r\n\r\n")
        data = head + f"\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
    return data


def test_every_message_has_a_case():
    assert {p.stem for p in MESSAGES.glob("*.dat")} == set(CASES)


async def read(reader: asyncio.StreamReader, timeout: float = 2.0) -> SIPMessage | None:
    return await asyncio.wait_for(read_message(reader), timeout)


async def final_responses(reader: asyncio.StreamReader, count: int) -> list[SIPMessage]:
    responses: list[SIPMessage] = []
    while len(responses) < count:
        message = await read(reader)
        assert message is not None, "connection closed"
        assert not message.is_request
        if (message.status_code or 0) >= 200:
            responses.append(message)
    return responses


@pytest.mark.parametrize("name", sorted(CASES))
async def test_torture_message(name: str):
    invites: list[Call] = []

    async def on_invite(call: Call) -> str:
        invites.append(call)
        return ANSWER

    expected = CASES[name]
    async with SIPServer(on_invite, host="127.0.0.1", port=0) as server:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            writer.write(load(name))
            await writer.drain()

            if expected is WAIT:
                with pytest.raises(TimeoutError):
                    await read(reader, timeout=0.5)
                assert not invites
                return
            if expected is DROP:
                writer.write(OPTIONS)
                (response,) = await final_responses(reader, 1)
                assert response.call_id == "probe"
                return

            assert isinstance(expected, list)
            responses = await final_responses(reader, len(expected))
            assert [r.status_code for r in responses] == expected
            if name in CLOSES:
                assert await read(reader) is None
                return
            last = responses[-1]
            if len(expected) == 1:
                request = SIPMessage.parse(load(name))
                assert last.call_id == request.call_id
                assert last.get_all("Via") == request.get_all("Via")
            answered = last.status_code == 200 and last.cseq is not None and last.cseq[1] == "INVITE"
            assert len(invites) == int(answered)  # on_invite only runs for calls it answers
            if answered:
                assert last.body.decode() == ANSWER
            if last.status_code in (405, 501):
                assert last.get("Allow")
            if name == "bext01":
                assert last.get("Unsupported") == "nothingSupportsThis, nothingSupportsThisEither"
            if name == "invut":
                assert last.get("Accept") == "application/sdp"
            assert all(get_tag(r.get("To") or "") for r in responses if r.get("To"))
        finally:
            writer.close()
