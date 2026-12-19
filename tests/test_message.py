import asyncio

import pytest

from sipai.message import SIPMessage, add_tag, extract_uri, get_tag, read_message

INVITE = (
    b"INVITE sip:agent@example.com SIP/2.0\r\n"
    b"v: SIP/2.0/TCP 10.0.0.1:5060;branch=z9hG4bK1, SIP/2.0/TCP 10.0.0.2;branch=z9hG4bK2\r\n"
    b'From: "Alice" <sip:alice@example.com>;tag=abc\r\n'
    b"To: <sip:agent@example.com>\r\n"
    b"i: call-1\r\n"
    b"CSeq: 1 INVITE\r\n"
    b"Subject: folded\r\n"
    b" line\r\n"
    b"l: 4\r\n"
    b"\r\n"
    b"v=0\n"
)


def test_parse_request_expands_compact_and_split_via():
    msg = SIPMessage.parse(INVITE)
    assert msg.is_request
    assert (msg.method, msg.uri) == ("INVITE", "sip:agent@example.com")
    assert msg.call_id == "call-1"
    assert msg.get_all("via") == ["SIP/2.0/TCP 10.0.0.1:5060;branch=z9hG4bK1", "SIP/2.0/TCP 10.0.0.2;branch=z9hG4bK2"]
    assert msg.get("Subject") == "folded line"
    assert msg.cseq == (1, "INVITE")
    assert msg.body == b"v=0\n"


def test_parse_response():
    msg = SIPMessage.parse(b"SIP/2.0 486 Busy Here\r\nCall-ID: x\r\n\r\n")
    assert not msg.is_request
    assert (msg.status_code, msg.reason) == (486, "Busy Here")


def test_parse_rejects_garbage():
    with pytest.raises(ValueError):
        SIPMessage.parse(b"hello\r\n\r\n")


def test_serialize_sets_content_length():
    msg = SIPMessage.response(200, headers=[("Content-Length", "999")], body="é".encode())
    assert msg.serialize().endswith(b"Content-Length: 2\r\n\r\n\xc3\xa9")


async def test_read_message_frames_pipelined_messages_and_skips_keepalives():
    reader = asyncio.StreamReader()
    reader.feed_data(b"\r\n\r\n" + INVITE + b"BYE sip:a SIP/2.0\r\nCall-ID: call-1\r\n\r\n")
    reader.feed_eof()
    first = await read_message(reader)
    second = await read_message(reader)
    assert first is not None and first.body == b"v=0\n"
    assert second is not None and second.method == "BYE"
    assert await read_message(reader) is None


def test_tags_and_uris():
    value = '"Bob" <sip:bob@example.com;transport=tcp>'
    assert extract_uri(value) == "sip:bob@example.com;transport=tcp"
    assert extract_uri("sip:bob@example.com;tag=1") == "sip:bob@example.com"
    tagged = add_tag(value, "xyz")
    assert tagged == value + ";tag=xyz"
    assert get_tag(tagged) == "xyz"
    assert add_tag(tagged, "other") == tagged
    assert get_tag("<sip:bob@example.com;tag=fake>") is None
