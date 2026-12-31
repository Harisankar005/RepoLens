from itertools import pairwise

import pytest

from repolens_api.indexing import chunker


@pytest.mark.parametrize("overlap", [0, 20, 99])
def test_fallback_overlap_always_advances(monkeypatch: pytest.MonkeyPatch, overlap: int) -> None:
    source = ("intro\n" + "é" * 98 + "\n" + "x" * 100 + "\nlast\n").encode()
    original_ranges = chunker._line_byte_ranges

    class BoundedRanges(list[tuple[int, int]]):
        reads = 0

        def __getitem__(self, index: int) -> tuple[int, int]:  # type: ignore[override]
            self.reads += 1
            assert self.reads < 100, "splitter failed to make progress"
            return super().__getitem__(index)

    monkeypatch.setattr(
        chunker, "_line_byte_ranges", lambda *args: BoundedRanges(original_ranges(*args))
    )

    def split() -> list[tuple[int, int]]:
        return chunker._split_span_by_lines(
            source, 0, len(source), max_chars=100, overlap_chars=overlap
        )

    spans = split()
    assert spans == split()
    assert spans[0][0] == 0
    assert spans[-1][1] == len(source)
    for start, end in spans:
        assert 0 < len(source[start:end].decode("utf-8")) <= 100
    for (start, end), (next_start, next_end) in pairwise(spans):
        assert start < next_start <= end < next_end
