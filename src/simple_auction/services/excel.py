import csv
import io
import logging
import os
from contextlib import contextmanager
from copy import copy
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter

from simple_auction.models import Lot
from simple_auction.services import storage

log = logging.getLogger(__name__)

# The field mapping also recognizes headers used by older app workbooks.
COLUMNS = [
    ("Lot Number", "lot_number", "Lot"),
    ("Title", "title", "Title"),
    ("Description", "desc", "Desc"),
    ("Owner", "owner", "Owner"),
    ("Book Number", "book_no", "Book #"),
    ("Serial", "serial", "Serial"),
    ("Condition", "condition", "Condition"),
    ("Year", "year", "Year"),
]
HEADERS = [header for header, _field, _old in COLUMNS]
_CSV_PUNCTUATION = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2010": "-",
        "\u2011": "-",
        "\u2013": "-",
        "\u2014": "-",
    }
)


def _column_fields(headers) -> list[str | None]:
    aliases = {name: field for header, field, old in COLUMNS for name in (header, old)}
    fields = [aliases.get(header) for header in headers]
    known = [field for field in fields if field is not None]
    if "lot_number" not in known or len(known) != len(set(known)):
        raise ValueError("Workbook has missing or ambiguous lot columns")
    return fields


def _order_columns(ws) -> None:
    """Reorder app columns without discarding extra columns or cell formatting."""
    headers = [cell.value for cell in ws[1]]
    if headers[: len(HEADERS)] == HEADERS:
        return
    fields = _column_fields(headers)
    order = [
        fields.index(field) if field in fields else None
        for _header, field, _old in COLUMNS
    ] + [i for i, field in enumerate(fields) if field is None]
    dimensions = {key: copy(value) for key, value in ws.column_dimensions.items()}
    for row in ws.iter_rows():
        originals = [copy(cell) for cell in row]
        for column, source in enumerate(order, 1):
            target = ws.cell(row[0].row, column)
            if source is None:
                target.value = None
                target._style = None
                target.comment = None
                target.hyperlink = None
                continue
            cell = originals[source]
            target.value = cell.value
            target._style = copy(cell._style)
            target.comment = copy(cell.comment)
            target.hyperlink = copy(cell.hyperlink)
    ws.column_dimensions.clear()
    for column, source in enumerate(order, 1):
        old_letter = get_column_letter(source + 1) if source is not None else ""
        if old_letter in dimensions:
            letter = get_column_letter(column)
            dimension = dimensions[old_letter]
            dimension.index = letter
            dimension.min = dimension.max = column
            ws.column_dimensions[letter] = dimension
    for column, header in enumerate(HEADERS, 1):
        ws.cell(1, column, header)


class ExcelLockedError(Exception):
    """The workbook is open in Excel and can't be written."""


def auction_path(folder: Path, auction_no: int) -> Path:
    return folder / f"{auction_no}.xlsx"


def list_auctions(folder: Path) -> list[int]:
    """Discover auctions and retry each pending save independently."""
    with storage.lock:
        unresolved = set()
        for journal in folder.glob(".*.xlsx.transaction"):
            stem = journal.name.removeprefix(".").removesuffix(".xlsx.transaction")
            if not stem.isdecimal():
                continue
            try:
                storage.recover(journal)
            except (storage.RecoveryError, OSError) as e:
                # Keep the number visible so opening it reports the recovery problem.
                log.warning("Cannot recover auction %s: %s", stem, e)
                unresolved.add(int(stem))
        return sorted(unresolved | {int(p.stem) for p in _auction_workbooks(folder)})


def _auction_workbooks(folder: Path):
    return (p for p in folder.glob("*.xlsx") if p.stem.isdecimal())


def create_auction(path: Path) -> None:
    with storage.lock:
        storage.recover(storage.journal_path(path))
        wb = Workbook()
        try:
            wb.active.append(HEADERS)
            _save(wb, path)
        finally:
            wb.close()


def load_auction(path: Path) -> list[Lot]:
    with storage.lock:
        storage.recover(storage.journal_path(path))
        wb = load_workbook(path, read_only=True)
        try:
            headers = next(wb.active.iter_rows(min_row=1, max_row=1, values_only=True))
            fields = _column_fields(headers)
            lot_column = fields.index("lot_number")
            rows = wb.active.iter_rows(min_row=2, values_only=True)
            return [
                _row_to_lot(row, headers) for row in rows if row[lot_column] is not None
            ]
        finally:
            wb.close()


def save_lot(path: Path, lot: Lot) -> None:
    with _edit_workbook(path) as wb:
        _put_lot(wb, lot)
        _save(wb, path)


def prepare_add(path: Path, lots: list[Lot]) -> tuple[bytes, list[Lot]]:
    with _edit_workbook(path) as wb:
        existing = {_lot_number(c[0].value) for c in wb.active.iter_rows(min_row=2)}
        added = []
        for lot in sorted(lots, key=lambda x: x.lot_number):
            if lot.lot_number not in existing:
                wb.active.append(_lot_to_row(lot))
                existing.add(lot.lot_number)
                added.append(lot)
        return _encode(wb), added


def prepare_delete(path: Path, lot_numbers: set[int]) -> bytes:
    with _edit_workbook(path) as wb:
        if not path.exists():
            raise FileNotFoundError(path)
        rows = [
            c[0].row
            for c in wb.active.iter_rows(min_row=2)
            if _lot_number(c[0].value) in lot_numbers
        ]
        for row in reversed(rows):
            wb.active.delete_rows(row)
        return _encode(wb)


def add_lots(path: Path, lots: list[Lot]) -> list[Lot]:
    """Append lots the workbook doesn't have yet (by lot number), in one save.
    Existing lots are left untouched. Returns the lots that were added."""
    with storage.lock:
        data, added = prepare_add(path, lots)
        _write_data(path, data)
        return added


def delete_lots(path: Path, lot_numbers: set[int]) -> None:
    with storage.lock:
        _write_data(path, prepare_delete(path, lot_numbers))


def validate_export_destination(destination: Path, auctions_dir: Path) -> None:
    """Reject live workbook paths (including case, symlink and hard-link aliases)."""
    resolved = destination.resolve()
    folder = auctions_dir.resolve()
    if any(
        path.parent == folder
        and path.suffix.lower() == ".xlsx"
        and path.stem.isdecimal()
        for path in (resolved, destination.absolute())
    ) or any(_same_file(destination, path) for path in _auction_workbooks(folder)):
        raise ValueError(
            "Choose an export filename outside the live auction workbooks."
        )


def _same_file(a: Path, b: Path) -> bool:
    if a.resolve() == b.resolve():
        return True
    try:
        return os.path.samefile(a, b)
    except FileNotFoundError, NotADirectoryError:
        return False


def export_auction(
    path: Path, destination: Path, *, auctions_dir: Path | None = None
) -> None:
    """Export lot columns as CSV or XLSX without editing the source workbook."""
    with _edit_workbook(path) as wb:
        if not path.exists():
            raise FileNotFoundError(path)
        if _same_file(path, destination):
            raise ValueError(
                "Choose an export filename other than the source workbook."
            )
        validate_export_destination(destination, auctions_dir or path.parent)
        _export_rows(wb.active.values, destination)


def export_lots(
    lots: list[Lot], destination: Path, *, auctions_dir: Path | None = None
) -> None:
    """Export shared lots with the same columns and formats as a local auction."""
    with storage.lock:
        if auctions_dir is not None:
            validate_export_destination(destination, auctions_dir)
        _export_rows([HEADERS, *map(_lot_to_row, lots)], destination)


def _export_rows(rows, destination: Path) -> None:
    if destination.suffix.lower() == ".csv":
        data = _csv_data(rows)
    elif destination.suffix.lower() == ".xlsx":
        data = _xlsx_data(rows)
    else:
        raise ValueError("Choose a CSV (.csv) or Excel (.xlsx) destination.")
    storage.atomic_write(destination, data)


def _csv_data(rows) -> bytes:
    stream = io.StringIO(newline="")
    end = HEADERS.index("Book Number") + 1
    writer = csv.writer(stream)
    for row in rows:
        if row[0] is None:
            continue
        # Proxibid Bulk Loader requires one physical line per lot.
        values = [
            " ".join(str(value).splitlines()) if value is not None else ""
            for value in row[:end]
        ]
        values[1] = values[1].translate(_CSV_PUNCTUATION)
        values[2] = values[2].translate(_CSV_PUNCTUATION)
        writer.writerow(values)
    return stream.getvalue().encode("cp1252")


def _xlsx_data(rows) -> bytes:
    wb = Workbook()
    try:
        ws = wb.active
        end = HEADERS.index("Book Number") + 1
        row_number = 0
        for row in rows:
            if row[0] is None:
                continue
            row_number += 1
            for column, value in enumerate(row[:end], 1):
                cell = ws.cell(row_number, column, value)
                # Text identifiers and listing text must not become formulas.
                if column > 1 and value is not None:
                    # Keep Excel's later CSV conversion to one line per lot.
                    cell.value = " ".join(str(value).splitlines())
                    cell.data_type = "s"
                if column == end:
                    cell.number_format = "@"
        return _encode(wb)
    finally:
        wb.close()


@contextmanager
def _edit_workbook(path: Path):
    with storage.lock:
        storage.recover(storage.journal_path(path))
        wb = load_workbook(path) if path.exists() else Workbook()
        try:
            if not path.exists():
                wb.active.append(HEADERS)
            else:
                _order_columns(wb.active)
            yield wb
        finally:
            wb.close()


def _put_lot(wb, lot: Lot) -> None:
    ws = wb.active
    row = _lot_to_row(lot)
    for cells in ws.iter_rows(min_row=2):
        if _lot_number(cells[0].value) == lot.lot_number:
            for cell, value in zip(cells, row):
                cell.value = value
            break
    else:
        ws.append(row)


def _encode(wb) -> bytes:
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def prepare_lot(path: Path, lot: Lot) -> bytes:
    """Encode an update without changing the original workbook."""
    with _edit_workbook(path) as wb:
        _put_lot(wb, lot)
        return _encode(wb)


def _save(wb, path: Path) -> None:
    _write_data(path, _encode(wb))


def _write_data(path: Path, data: bytes) -> None:
    try:
        storage.atomic_write(path, data)
    except PermissionError as e:
        raise ExcelLockedError(path) from e


def _lot_to_row(lot: Lot) -> list:
    return [getattr(lot, field) for _header, field, _old in COLUMNS]


def _lot_number(value) -> int | None:
    return int(value) if value is not None else None


def _row_to_lot(row: tuple, headers=HEADERS) -> Lot:
    values = {
        field: value
        for field, value in zip(_column_fields(headers), row)
        if field is not None
    }
    year = values.get("year")
    condition = values.get("condition")
    book_no = values.get("book_no")
    return Lot(
        lot_number=_lot_number(values["lot_number"]),
        serial=values.get("serial") or "",
        condition=str(condition).strip() if condition is not None else "",
        title=values.get("title") or "",
        desc=values.get("desc") or "",
        owner=values.get("owner") or "",
        book_no=str(book_no) if book_no is not None else "",
        year=int(year) if year else None,
    )
