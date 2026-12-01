"""Wire compatibility for the shared browser and file CSV encoder."""

import csv
import io
from collections.abc import Iterator, Sequence
from decimal import Decimal
from typing import SupportsIndex

import pytest

from endoreg_db.services.media.csv_export import csv_lines

pytestmark = pytest.mark.no_db


class _CustomString(str):
    def __str__(self) -> str:
        return "other text"


class _CustomCell:
    def __str__(self) -> str:
        return "@text from an object"


@pytest.mark.parametrize(
    ("fields", "sanitized"),
    [
        ([], []),
        ([None], [None]),
        ([""], [""]),
        ([None, "", None], [None, "", None]),
        (
            ["a,b", 'a"b', "a\rb", "a\nb", "a\r\nb"],
            ["a,b", 'a"b', "a\rb", "a\nb", "a\r\nb"],
        ),
        (
            ["=x", "+x", "-x", "@x", "\tx", "\rx", "\nx"],
            ["'=x", "'+x", "'-x", "'@x", "'\tx", "'\rx", "'\nx"],
        ),
        (
            [-3, Decimal("-1.20"), True, b"bytes", _CustomCell()],
            [-3, Decimal("-1.20"), True, b"bytes", "@text from an object"],
        ),
        (
            ["deutsch ä", "🏥", "\x00", "\ud800,\udfff", _CustomString("actual text")],
            ["deutsch ä", "🏥", "\x00", "\ud800,\udfff", "actual text"],
        ),
        (["=\ud800", "\udfff=", "\n\ud800"], ["'=\ud800", "\udfff=", "'\n\ud800"]),
    ],
)
def test_matches_cpython_csv_dialect(
    fields: Sequence[object], sanitized: Sequence[object]
) -> None:
    expected = io.StringIO(newline="")
    csv.writer(expected).writerow(sanitized)
    assert list(csv_lines([fields])) == [expected.getvalue()]


def test_csv_encodes_one_row_at_a_time() -> None:
    consumed: list[int] = []

    def rows() -> Iterator[Sequence[object]]:
        for index in range(2):
            consumed.append(index)
            yield [index]

    lines = csv_lines(rows())
    assert consumed == []
    assert next(lines) == "0\r\n"
    assert consumed == [0]
    assert next(lines) == "1\r\n"
    assert list(lines) == []


def test_csv_preserves_string_subclass_hooks_during_row_iteration() -> None:
    events: list[str] = []

    class Formula(str):
        def startswith(
            self,
            prefix: str | tuple[str, ...],
            start: SupportsIndex | None = None,
            end: SupportsIndex | None = None,
            /,
        ) -> bool:
            events.append(f"test {self}")
            return super().startswith(prefix, start, end)

        def __radd__(self, prefix: str) -> str:
            events.append(f"prefix {self}")
            return f"custom {prefix}{self}"

    class Row(list[object]):
        def __iter__(self) -> Iterator[object]:
            for cell in super().__iter__():
                events.append(f"read {cell}")
                yield cell

    assert list(csv_lines([Row([Formula("=a"), Formula("=b")])])) == [
        "custom '=a,custom '=b\r\n"
    ]
    assert events == [
        "read =a",
        "test =a",
        "prefix =a",
        "read =b",
        "test =b",
        "prefix =b",
    ]


def test_csv_does_not_request_row_iterator_length_hint() -> None:
    class Cells(Iterator[object]):
        def __init__(self, cells: Iterator[object]) -> None:
            self.cells = cells

        def __next__(self) -> object:
            return next(self.cells)

        def __length_hint__(self) -> int:
            raise AssertionError("CSV row encoder requested a length hint")

    class Row(list[object]):
        def __iter__(self) -> Iterator[object]:
            return Cells(super().__iter__())

    assert list(csv_lines([Row(["=a", 2])])) == ["'=a,2\r\n"]
