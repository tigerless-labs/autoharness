"""digest() keeps only the newest exchanges, so it must not load the history before them."""
import json
import tracemalloc

from autoharness.hook import capture


def _record(role, text):
    return json.dumps({"type": role, "message": {"content": text}}, ensure_ascii=False) + "\n"


def test_digest_memory_does_not_grow_with_the_transcript(tmp_path):
    transcript = tmp_path / "long.jsonl"
    old = _record("assistant", "界" * 20_000)
    with open(transcript, "w", encoding="utf-8") as f:
        for _ in range(400):
            f.write(old)
        f.write(_record("user", "newest question"))
    size = transcript.stat().st_size
    tracemalloc.start()
    try:
        result = capture.digest(transcript, size)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert "newest question" in result
    assert peak < size / 2


def test_lines_backward_matches_a_full_read_at_every_chunk_size(tmp_path):
    transcript = tmp_path / "raw.jsonl"
    data = "first 界\r\nsecond é\n\nthird \u2028 tail\nno newline 界".encode() + b"\xff"
    transcript.write_bytes(data)
    for end in range(len(data) + 3):
        full = data[:end].decode("utf-8", errors="replace").splitlines()
        expected = [line for line in reversed(full) if line]
        for chunk in range(1, 9):
            lines = capture._lines_backward(transcript, end, chunk)
            assert [line for line in lines if line] == expected
