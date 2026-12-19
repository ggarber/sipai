from sipai.sdp import build_audio, choose_payload_type, parse_audio

OFFER = "v=0\r\nc=IN IP4 10.0.0.1\r\nm=audio 4000 RTP/AVP 8 0 101\r\nc=IN IP4 10.0.0.2\r\nm=video 5000 RTP/AVP 96\r\n"


def test_parse_audio_prefers_media_level_connection():
    audio = parse_audio(OFFER)
    assert audio is not None
    assert (audio.host, audio.port, audio.payload_types) == ("10.0.0.2", 4000, [8, 0, 101])


def test_parse_audio_without_audio():
    assert parse_audio("v=0\r\nm=video 5000 RTP/AVP 96\r\n") is None


def test_choose_payload_type_follows_offer_order():
    assert choose_payload_type([101, 8, 0]) == 8
    assert choose_payload_type([9, 101]) is None


def test_build_audio_round_trips():
    audio = parse_audio(build_audio("192.0.2.5", 6000, [0, 8]))
    assert audio is not None
    assert (audio.host, audio.port, audio.payload_types) == ("192.0.2.5", 6000, [0, 8])
