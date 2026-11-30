"""Files the owner hands to the agent: stored, and turned into something the agent can read.

The agent has no file access, so an upload reaches it only in two shapes made here:

- **A table.** A CSV, or each sheet of an Excel workbook, becomes a parquet file that the
  sandboxed DuckDB connection exposes as a view (`file3`, `file3_prices`), so a hypothesis
  can use it in SQL like any other table.
- **Text.** A text file, or the text layer of a PDF, is kept as plain text the agent reads a
  piece at a time.

Any file is accepted and kept. One that fits neither shape is stored with a note saying why
it cannot be read, and the agent sees only that note.

An uploaded file is outside input, whoever chose it. Nothing in it is run, no name from it
reaches the file system, and its contents are data to the agent, never instruction.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import duckdb

from gobrrr import db
from gobrrr.config import paths

MAX_FILE_BYTES = 25 * 1024 * 1024
# An Excel workbook is a zip. This bounds what it may unpack to.
MAX_UNPACKED_BYTES = 400 * 1024 * 1024
MAX_SHEETS = 20
MAX_COLUMNS = 300
MAX_CELLS = 5_000_000
MAX_PDF_PAGES = 500
MAX_TEXT_CHARS = 5_000_000
MAX_NAME = 150

KINDS = ("csv", "xlsx", "pdf", "text", "binary")
_TABLE_NAME = re.compile(r"file[0-9]{1,9}(_[a-z0-9_]{1,40})?")
_DELIMITED = {".csv": ",", ".tsv": "\t", ".tab": "\t", ".psv": "|"}
# Words DuckDB will not take as a bare column name.
_RESERVED = frozenset(
    [
        "all",
        "and",
        "any",
        "as",
        "asc",
        "between",
        "by",
        "case",
        "cast",
        "check",
        "column",
        "create",
        "default",
        "desc",
        "distinct",
        "do",
        "else",
        "end",
        "except",
        "false",
        "for",
        "foreign",
        "from",
        "group",
        "having",
        "in",
        "inner",
        "intersect",
        "into",
        "is",
        "join",
        "left",
        "like",
        "limit",
        "not",
        "null",
        "offset",
        "on",
        "or",
        "order",
        "outer",
        "primary",
        "references",
        "right",
        "select",
        "table",
        "then",
        "to",
        "true",
        "union",
        "unique",
        "using",
        "when",
        "where",
        "window",
        "with",
    ]
)


class UploadError(ValueError):
    pass


def _dirs() -> tuple[Path, Path, Path]:
    root = paths().uploads
    dirs = (root / "files", root / "text", root / "tables")
    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)
    return dirs


def table_path(name: str) -> Path:
    """Where a table's parquet file lives. The name must be one this module made."""
    if not _TABLE_NAME.fullmatch(name):
        raise UploadError(f"no uploaded table {name!r}")
    return paths().uploads / "tables" / f"{name}.parquet"


# ----------------------------------------------------------------------------- naming


def clean_name(name: str) -> str:
    """A display name: the last path part, printable, of bounded length. Never a path."""
    name = re.split(r"[\\/]", str(name))[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip().strip(".")
    return name[:MAX_NAME] or "file"


def _slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:limit].strip("_")


def column_names(raw: list[str]) -> list[str]:
    """Turn header cells into distinct names that work unquoted in SQL."""
    names: list[str] = []
    for index, cell in enumerate(raw, start=1):
        name = _slug(str(cell), 60) or f"col{index}"
        if name[0].isdigit():
            name = "c_" + name
        if name in _RESERVED:
            name += "_"
        base, n = name, 2
        while name in names:
            name, n = f"{base}_{n}", n + 1
        names.append(name)
    return names


# --------------------------------------------------------------------------- sniffing


def _decode(data: bytes) -> str | None:
    """The file as text, or None if it is not text."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\x00" in data[:65536]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    text = data.decode("cp1252", errors="replace")
    sample = text[:20000]
    odd = sum(1 for ch in sample if not ch.isprintable() and ch not in "\r\n\t")
    return text if odd <= len(sample) // 100 else None


def _delimiter(name: str, text: str) -> str | None:
    """The delimiter if this text is a table, judged by its name and then by its shape."""
    suffix = Path(name).suffix.lower()
    if suffix in _DELIMITED:
        return _DELIMITED[suffix]
    if suffix not in ("", ".txt", ".dat"):
        return None
    lines = [line for line in text[:65536].splitlines() if line.strip()][:20]
    if len(lines) < 3:
        return None
    for delimiter in (",", "\t", ";", "|"):
        counts = {line.count(delimiter) for line in lines}
        if len(counts) == 1 and counts.pop() >= 1:
            return delimiter
    return None


def sniff(name: str, data: bytes) -> tuple[str, str | None, str | None]:
    """Decide what a file is from its bytes. Returns (kind, text if it is text, a problem)."""
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                members = set(archive.namelist())
        except zipfile.BadZipFile:
            return "binary", None, "it looks like a zip archive but cannot be opened"
        if "xl/workbook.xml" in members:
            return "xlsx", None, None
        return "binary", None, "it is a zip archive or an Office file other than an Excel workbook"
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        return "binary", None, "it is an old Office format (.xls or .doc): save it as .xlsx or .csv"
    if data.startswith(b"%PDF-"):
        return "pdf", None, None
    text = _decode(data)
    if text is None:
        return "binary", None, "it is not text, a spreadsheet or a PDF"
    return ("csv" if _delimiter(name, text) else "text"), text, None


# ----------------------------------------------------------------------------- tables


def _csv_to_table(csv_path: Path, delimiter: str, out: Path) -> dict[str, Any]:
    """Load a delimited file with DuckDB, rename its columns, and write it as parquet."""
    con = duckdb.connect()
    try:
        source = None
        for all_varchar in (False, True):
            try:
                # sample_size -1 reads every row before choosing types, so a type never
                # turns out wrong on row 50,000.
                con.execute(
                    "CREATE OR REPLACE TABLE loaded AS SELECT * FROM read_csv(?, header = true, "
                    "delim = ?, sample_size = -1, all_varchar = ?, null_padding = true)",
                    [str(csv_path), delimiter, all_varchar],
                )
                source = "loaded"
                break
            except duckdb.Error:
                continue
        if source is None:
            raise UploadError("it could not be read as a table")
        described = con.execute("DESCRIBE loaded").fetchall()
        if not described:
            raise UploadError("it has no columns")
        if len(described) > MAX_COLUMNS:
            raise UploadError(f"it has more than {MAX_COLUMNS} columns")
        names = column_names([row[0] for row in described])
        select = ", ".join(
            '"' + row[0].replace('"', '""') + f'" AS {name}'
            for row, name in zip(described, names, strict=True)
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            out.chmod(0o600)
            out.unlink()
        con.execute(
            f"COPY (SELECT {select} FROM loaded) TO '{str(out).replace(chr(39), chr(39) * 2)}' "
            "(FORMAT parquet)"
        )
        # Read-only, like the price files: the sandbox cannot write, and neither should a bug.
        out.chmod(0o444)
        count = con.execute("SELECT count(*) FROM loaded").fetchone()
        columns = [
            {"name": name, "type": str(row[1])} for row, name in zip(described, names, strict=True)
        ]
        return {"columns": columns, "row_count": int(count[0]) if count else 0}
    finally:
        con.close()


def _guess_date_column(columns: list[dict[str, str]]) -> str | None:
    """The column that most plainly says when a row became known, if there is one."""
    dated = [c["name"] for c in columns if c["type"].startswith(("DATE", "TIMESTAMP"))]
    for preferred in ("known_date", "date"):
        if preferred in dated:
            return preferred
    return dated[0] if dated else None


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else value.isoformat(sep=" ")
    if isinstance(value, date | time):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return str(value)


def _sheets(data: bytes) -> list[tuple[str, list[list[str]]]]:
    """Every worksheet of a workbook as (name, rows of text cells), header row first."""
    import openpyxl

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(info.file_size for info in archive.infolist()) > MAX_UNPACKED_BYTES:
            raise UploadError("the workbook unpacks to more than this system will read")
    try:
        book = openpyxl.load_workbook(
            io.BytesIO(data), read_only=True, data_only=True, keep_links=False
        )
    except Exception as exc:
        raise UploadError(f"the workbook could not be opened ({type(exc).__name__})") from None
    sheets: list[tuple[str, list[list[str]]]] = []
    cells = 0
    try:
        for sheet in book.worksheets[:MAX_SHEETS]:
            rows: list[list[str]] = []
            for raw in sheet.iter_rows(values_only=True):
                row = [_cell(value) for value in raw]
                while row and not row[-1]:
                    row.pop()
                if not row and not rows:
                    continue  # blank rows above the header
                cells += len(row)
                if cells > MAX_CELLS:
                    raise UploadError(f"the workbook has more than {MAX_CELLS:,} filled cells")
                rows.append(row)
            while rows and not rows[-1]:
                rows.pop()
            if rows:
                sheets.append((str(sheet.title), rows))
    finally:
        book.close()
    return sheets


def _write_csv(rows: list[list[str]], target: Path) -> None:
    width = max(len(row) for row in rows)
    header = [cell or f"col{index}" for index, cell in enumerate(rows[0], start=1)]
    header += [f"col{index}" for index in range(len(header) + 1, width + 1)]
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows[1:]:
            writer.writerow(row + [""] * (width - len(row)))


def _make_tables(
    con: sqlite3.Connection, upload_id: int, parts: list[tuple[str, Path, str]]
) -> None:
    """Turn (sheet name, csv path, delimiter) parts into tables and record them."""
    taken: set[str] = set()
    for sheet, csv_path, delimiter in parts:
        name = f"file{upload_id}"
        if len(parts) > 1:
            base = f"{name}_{_slug(sheet, 30) or 'sheet'}"
            name, n = base, 2
            while name in taken:
                name, n = f"{base}_{n}", n + 1
        taken.add(name)
        made = _csv_to_table(csv_path, delimiter, table_path(name))
        con.execute(
            "INSERT INTO upload_tables (upload_id, name, sheet, columns, row_count, date_column, "
            "date_note) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                upload_id,
                name,
                sheet[:200],
                json.dumps(made["columns"]),
                made["row_count"],
                _guess_date_column(made["columns"]),
                "chosen automatically when the file was read",
            ),
        )


def _pdf_text(data: bytes) -> str:
    import pypdf

    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise UploadError("the PDF is password protected")
        pages = []
        for index, page in enumerate(reader.pages):
            if index >= MAX_PDF_PAGES:
                pages.append(f"[stopped after {MAX_PDF_PAGES} pages]")
                break
            pages.append(f"[page {index + 1}]\n{page.extract_text() or ''}")
    except UploadError:
        raise
    except Exception as exc:
        raise UploadError(f"the PDF could not be read ({type(exc).__name__})") from None
    text = "\n\n".join(pages)
    if not re.sub(r"\[page \d+\]|\s", "", text):
        raise UploadError("the PDF has no text layer (it may be a scan)")
    return text


# ------------------------------------------------------------------------------ store


def _process(
    con: sqlite3.Connection, upload_id: int, sha: str, kind: str, name: str, data: bytes
) -> None:
    """Make the readable shapes for one stored file. Raises UploadError if it cannot."""
    _, text_dir, _ = _dirs()
    text: str | None = None
    with tempfile.TemporaryDirectory(dir=paths().uploads) as scratch:
        if kind == "pdf":
            text = _pdf_text(data)
        elif kind in ("text", "csv"):
            text = _decode(data) or ""
        if text is not None:
            text = text[:MAX_TEXT_CHARS]
            (text_dir / f"{sha}.txt").write_text(text, encoding="utf-8")
            con.execute("UPDATE uploads SET text_chars = ? WHERE id = ?", (len(text), upload_id))
        if kind == "csv":
            source = Path(scratch) / "table.csv"
            source.write_text(text or "", encoding="utf-8")
            _make_tables(con, upload_id, [("", source, _delimiter(name, text or "") or ",")])
        elif kind == "xlsx":
            parts = []
            for index, (sheet, rows) in enumerate(_sheets(data)):
                target = Path(scratch) / f"sheet{index}.csv"
                _write_csv(rows, target)
                parts.append((sheet, target, ","))
            if not parts:
                raise UploadError("the workbook has no filled worksheet")
            _make_tables(con, upload_id, parts)


def store(name: str, data: bytes, con: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Keep a file and make it readable. Returns its record, tables included.

    The same bytes uploaded twice are one upload. A file that cannot be read is still kept,
    with `problem` saying why.
    """
    if not data:
        raise UploadError("the file is empty")
    if len(data) > MAX_FILE_BYTES:
        raise UploadError(f"the file is over {MAX_FILE_BYTES // (1024 * 1024)} MB")
    con = con or db.connect()
    name = clean_name(name)
    sha = hashlib.sha256(data).hexdigest()
    existing = con.execute("SELECT id FROM uploads WHERE sha256 = ?", (sha,)).fetchone()
    if existing:
        return {**detail(con, existing["id"]), "duplicate": True}
    kind, _, problem = sniff(name, data)
    files, _, _ = _dirs()
    target = files / sha
    # The name on disk is the hash, so nothing from the upload chooses a path.
    handle, temporary = tempfile.mkstemp(dir=files)
    with os.fdopen(handle, "wb") as out:
        out.write(data)
    os.chmod(temporary, 0o400)
    os.replace(temporary, target)
    upload_id = int(
        con.execute(
            "INSERT INTO uploads (name, sha256, size, kind, problem, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (name, sha, len(data), kind, problem, db.now()),
        ).lastrowid
        or 0
    )
    if problem is None:
        try:
            _process(con, upload_id, sha, kind, name, data)
        except UploadError as exc:
            problem = str(exc)
        except Exception as exc:  # noqa: BLE001 - a file no parser expected is kept, not lost
            problem = f"it could not be read ({type(exc).__name__})"
        if problem:
            con.execute("UPDATE uploads SET problem = ? WHERE id = ?", (problem, upload_id))
    return detail(con, upload_id)


# ---------------------------------------------------------------------------- reading


def _tables(con: sqlite3.Connection, where: str = "", *params: Any) -> list[dict[str, Any]]:
    found = []
    for row in con.execute(
        f"SELECT upload_id, name, sheet, columns, row_count, date_column, date_note "
        f"FROM upload_tables {where} ORDER BY id",
        params,
    ).fetchall():
        table = dict(row)
        table["columns"] = json.loads(table["columns"])
        found.append(table)
    return found


def tables(con: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Every uploaded table whose parquet file exists."""
    if con is None:
        if not paths().state.exists():
            return []
        con = db.connect()
    return [table for table in _tables(con) if table_path(table["name"]).exists()]


def detail(con: sqlite3.Connection, upload_id: int) -> dict[str, Any]:
    row = con.execute(
        "SELECT id, name, size, kind, text_chars, problem, created_at FROM uploads WHERE id = ?",
        (upload_id,),
    ).fetchone()
    if row is None:
        raise UploadError(f"no upload #{upload_id}")
    return {**dict(row), "tables": _tables(con, "WHERE upload_id = ?", upload_id)}


def listing(con: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    ids = con.execute("SELECT id FROM uploads ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [detail(con, row["id"]) for row in ids]


def read_text(
    con: sqlite3.Connection, upload_id: int, offset: int = 0, limit: int = 6000
) -> dict[str, Any]:
    """A piece of an upload's text."""
    row = con.execute(
        "SELECT sha256, name, kind, text_chars, problem FROM uploads WHERE id = ?", (upload_id,)
    ).fetchone()
    if row is None:
        raise UploadError(f"no upload #{upload_id}")
    source = paths().uploads / "text" / f"{row['sha256']}.txt"
    if not row["text_chars"] or not source.exists():
        reason = row["problem"] or "it is a spreadsheet: query its tables with sql instead"
        raise UploadError(f"upload #{upload_id} ({row['name']}) has no text to read: {reason}")
    offset, limit = max(0, int(offset)), max(1, min(int(limit), 20000))
    with source.open(encoding="utf-8") as handle:
        text = handle.read()[offset : offset + limit]
    return {
        "upload_id": upload_id,
        "name": row["name"],
        "offset": offset,
        "text": text,
        "total_chars": row["text_chars"],
        "more": offset + len(text) < row["text_chars"],
    }


def used_in_a_study(con: sqlite3.Connection, table: str) -> bool:
    """Whether any recorded study read this table."""
    return bool(
        con.execute(
            "SELECT 1 FROM studies s, json_each(s.result, '$.uploaded_tables') t "
            "WHERE json_extract(t.value, '$.name') = ? LIMIT 1",
            (table,),
        ).fetchone()
    )


def set_date_column(
    con: sqlite3.Connection, table: str, column: str | None, note: str, author: str = "human"
) -> dict[str, Any]:
    """Say which column of a table tells when each row became known, or that none does.

    This column is what the look-ahead check hides the future by, so changing it changes
    what a backtest is allowed to see. Every change is logged. Once a study has used the
    table, only the owner may change it: the agent's results must not depend on a switch
    the agent holds.
    """
    found = _tables(con, "WHERE name = ?", table)
    if not found:
        raise UploadError(f"no uploaded table {table!r}")
    if author not in ("human", "agent"):
        raise UploadError("author must be human or agent")
    if not note.strip():
        raise UploadError("say why this column is when each row became known")
    before = found[0]["date_column"]
    if column == before:
        return found[0]
    if author == "agent" and used_in_a_study(con, table):
        raise UploadError(
            f"a study has already used {table} with its date column as "
            f"{before or 'none'}. Only the owner can change it now, on the Agent page. "
            "Tell them which column you think is right and why"
        )
    if column is not None:
        if column not in [c["name"] for c in found[0]["columns"]]:
            raise UploadError(f"{table} has no column {column!r}")
        duck = duckdb.connect()
        try:
            total, bad = duck.execute(
                f'SELECT count("{column}"), count(*) FILTER (WHERE "{column}" IS NOT NULL '
                f'AND TRY_CAST("{column}" AS DATE) IS NULL) FROM read_parquet(?)',
                [str(table_path(table))],
            ).fetchall()[0]
        except duckdb.Error:
            raise UploadError(f"{table} could not be read") from None
        finally:
            duck.close()
        if not total or bad:
            raise UploadError(
                f"{column} cannot be the date column: {bad} of its values are not dates"
                if bad
                else f"{column} cannot be the date column: it is empty"
            )
    con.execute(
        "UPDATE upload_tables SET date_column = ?, date_note = ? WHERE name = ?",
        (column, note.strip()[:500], table),
    )
    con.execute(
        "INSERT INTO upload_changes (at, table_name, old_value, new_value, note, author) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (db.now(), table, before, column, note.strip()[:500], author),
    )
    return _tables(con, "WHERE name = ?", table)[0]
