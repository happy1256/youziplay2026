import struct
from pathlib import Path


def test_embedding_binary_format(tmp_path: Path):
    values = [0.0] * 512
    target = tmp_path / "emb.bin"
    target.write_bytes(struct.pack("<512f", *values))
    assert target.stat().st_size == 512 * 4
