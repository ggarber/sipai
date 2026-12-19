from sipai import Call, CallState, SIPError, SIPMessage


def make_call() -> Call:
    request = SIPMessage.request(
        "INVITE",
        "sip:agent@example.com",
        [
            ("From", '"Alice" <sip:alice@example.com>;tag=1'),
            ("To", "<sip:agent@example.com>"),
            ("Call-ID", "abc"),
            ("X-Customer", "42"),
            ("X-Customer", "43"),
        ],
        b"v=0\r\n",
    )
    return Call(request=request, remote_addr=None)


def test_call_properties():
    call = make_call()
    assert call.call_id == "abc"
    assert call.uri == "sip:agent@example.com"
    assert call.from_uri == "sip:alice@example.com"
    assert call.to_uri == "sip:agent@example.com"
    assert call.offer == "v=0\r\n"
    assert call.headers["X-Customer"] == ["42", "43"]
    assert call.state is CallState.RINGING
    assert len(call.local_tag) == 8


def test_sip_error_default_reason():
    assert str(SIPError(486)) == "486 Busy Here"
    assert SIPError(499).reason == "Error"
