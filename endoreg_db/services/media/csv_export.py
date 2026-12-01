"""Shared comma-separated value encoding for browser and file exports."""

from collections.abc import Iterable, Iterator, Sequence
from typing import cast

from endoreg_db import endoreg_rust_backend as native


def encode_csv_cell(value: object) -> object:
    """Prevent spreadsheet interpretation of text while preserving numeric cells."""
    return native.neutralize_csv_cells((value,))[0]


def _cell_bytes(value: object) -> bytes:
    if value is None:
        return b""
    # csv.writer uses the actual string contents for str subclasses and calls
    # str() only for other types. Surrogate code points also round trip.
    text = cast(str, value) if issubclass(type(value), str) else str(value)
    return str.encode(text, "utf-8", "surrogatepass")


def csv_lines(rows: Iterable[Sequence[object]]) -> Iterator[str]:
    """Encode bounded rows using the same cell policy as file exports."""
    for row in rows:
        escaped = native.neutralize_csv_cells(row)
        encoded = native.encode_csv_row([_cell_bytes(value) for value in escaped])
        yield encoded.decode("utf-8", "surrogatepass")
