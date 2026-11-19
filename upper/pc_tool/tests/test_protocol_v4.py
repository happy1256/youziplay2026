from opi_host import protocol_v4 as P
def test_44_roundtrip():
    assert len(P.COMMANDS)==44
    for cid,info in P.BY_ID.items():
        assert P.pack(cid)==bytes((0xAA,0x55,0x00,cid,0xFB))
def test_sticky():
    buf=bytearray(bytes((0xAA,0x55,0x00,0x01,0xFB))+bytes((0xAA,0x55,0x00,0x2C,0xFB)))
    assert P.parse_stream(buf)==[0x01,0x2C]
def test_half():
    buf=bytearray(b"\xaa\x55"); assert P.parse_stream(buf)==[]
    buf.extend(b"\x00\x0e\xfb"); assert P.parse_stream(buf)==[0x0E]
