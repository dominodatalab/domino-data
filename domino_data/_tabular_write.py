"""Flight SQL ingest requests that write an Arrow table through the Datasource Proxy."""

from typing import Dict, List, Literal, NamedTuple, Optional, Tuple

import json

import numpy
import pyarrow
from pyarrow import compute, types

WriteMode = Literal["fail", "append", "replace", "truncate"]

TABLE_NOT_EXIST_CREATE = 1
TABLE_EXISTS_FAIL = 1
TABLE_EXISTS_APPEND = 2
TABLE_EXISTS_REPLACE = 3

IF_TABLE_EXISTS: Dict[str, Tuple[int, Dict[str, str]]] = {
    "fail": (TABLE_EXISTS_FAIL, {}),
    "append": (TABLE_EXISTS_APPEND, {}),
    "replace": (TABLE_EXISTS_REPLACE, {}),
    "truncate": (TABLE_EXISTS_REPLACE, {"domino.ifExists": "truncate"}),
}

INGEST_TYPE_URL = b"type.googleapis.com/arrow.flight.protocol.sql.CommandStatementIngest"

BATCH_BYTES = 1 << 20
MAX_ROW_BYTES = 7 << 19

QUOTES = ('"', "`")

OFFSET_BYTES = {
    pyarrow.string(): 4,
    pyarrow.binary(): 4,
    pyarrow.large_string(): 8,
    pyarrow.large_binary(): 8,
}
FIXED_WIDTH_TYPES = (
    types.is_null,
    types.is_boolean,
    types.is_int8,
    types.is_int16,
    types.is_int32,
    types.is_int64,
    types.is_float32,
    types.is_float64,
    types.is_decimal128,
    types.is_date32,
    types.is_timestamp,
)


class TableRef(NamedTuple):
    """Target table of a write, as the name parts the proxy receives."""

    catalog: Optional[str]
    schema: Optional[str]
    table: str


def parse_table_name(name: str) -> TableRef:
    """Split a dotted name on dots outside quotes into right-aligned catalog, schema, table."""
    if not isinstance(name, str):
        raise ValueError(f"table_name must be a string, not {type(name).__name__}")
    parts = []
    position = 0
    while True:
        part, position = _read_part(name, position)
        parts.append(part)
        if position == len(name):
            break
        position += 1
    if len(parts) > 3:
        raise ValueError(f"Table name {name!r} has more than three dot-separated parts")
    table = parts.pop()
    schema = parts.pop() if parts else None
    catalog = parts.pop() if parts else None
    return TableRef(catalog, schema, table)


def _read_part(name: str, start: int) -> Tuple[str, int]:
    if start == len(name) or name[start] not in QUOTES:
        end = name.find(".", start)
        end = len(name) if end == -1 else end
        part = name[start:end]
        if not part:
            raise ValueError(f"Table name {name!r} has an empty part")
        if any(quote in part for quote in QUOTES):
            raise ValueError(f"Table name {name!r} has a part that is only partly quoted")
        if part != part.strip():
            raise ValueError(
                f"Table name {name!r} has spaces around {part.strip()!r}. Remove them, or put "
                "the part in double quotes to use it exactly as written"
            )
        if part.startswith("["):
            raise ValueError(
                f"Table name {name!r} has a part in brackets. Put the part in double quotes "
                "instead to use it exactly as written"
            )
        return part, end

    quote = name[start]
    pieces = []
    position = start + 1
    while True:
        close = name.find(quote, position)
        if close == -1:
            raise ValueError(f"Table name {name!r} has an unbalanced {quote}")
        pieces.append(name[position:close])
        if not name.startswith(quote, close + 1):
            break
        pieces.append(quote)
        position = close + 2
    end = close + 1
    if end < len(name) and name[end] != ".":
        raise ValueError(f"Table name {name!r} has text after a closing {quote}")
    identifier = "".join(pieces)
    if not identifier:
        raise ValueError(f"Table name {name!r} has an empty part")
    return '"' + identifier.replace('"', '""') + '"', end


def ingest_options(
    datasource_id: str,
    row_count: int,
    config: Optional[Dict[str, str]],
    credential: Optional[Dict[str, str]],
) -> Dict[str, str]:
    """Build the domino.* options of an ingest command, refusing arguments of the wrong type."""
    if not isinstance(datasource_id, str):
        raise ValueError(f"datasource_id must be a string, not {type(datasource_id).__name__}")
    options = {"domino.datasourceId": datasource_id, "domino.rowCount": str(row_count)}
    overwrites = (
        ("config", "domino.configOverwrites", config),
        ("credential", "domino.credentialOverwrites", credential),
    )
    for argument, option, values in overwrites:
        if values is None:
            continue
        if not isinstance(values, dict):
            raise ValueError(f"{argument} must be a dict, not {type(values).__name__}")
        for key, value in values.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError(
                    f"{argument} must map strings to strings, not {key!r} to "
                    f"{type(value).__name__}"
                )
        if values:
            options[option] = json.dumps(values)
    return options


def ingest_command(target: TableRef, if_table_exists: str, options: Dict[str, str]) -> bytes:
    """Encode Any(CommandStatementIngest) as Go's deterministic Marshal does, options by key."""
    if not isinstance(if_table_exists, str) or if_table_exists not in IF_TABLE_EXISTS:
        raise ValueError(
            f"if_table_exists must be one of {', '.join(IF_TABLE_EXISTS)}, "
            f"not {if_table_exists!r}"
        )
    if_exists, mode_options = IF_TABLE_EXISTS[if_table_exists]
    options = {**options, **mode_options}

    definition = _varint_field(1, TABLE_NOT_EXIST_CREATE) + _varint_field(2, if_exists)
    command = _bytes_field(1, definition) + _bytes_field(2, target.table.encode())
    if target.schema is not None:
        command += _bytes_field(3, target.schema.encode())
    if target.catalog is not None:
        command += _bytes_field(4, target.catalog.encode())
    for key in sorted(options):
        entry = _bytes_field(1, key.encode()) + _bytes_field(2, options[key].encode())
        command += _bytes_field(1000, entry)
    return _bytes_field(1, INGEST_TYPE_URL) + _bytes_field(2, command)


def record_count(metadata: Optional[pyarrow.Buffer]) -> int:
    """Decode the int64 DoPutUpdateResult.record_count, which proto3 omits when zero."""
    if metadata is None:
        raise ValueError("The proxy did not report the rows written")
    data = metadata.to_pybytes()
    if not data:
        return 0
    if data[0] != 0x08:
        raise ValueError(f"The proxy reported the rows written as {data.hex()}")
    count, end = _read_varint(data, 1)
    if end != len(data):
        raise ValueError(f"The proxy reported the rows written as {data.hex()}")
    return count - (1 << 64) if count >> 63 else count


def decode_dictionaries(table: pyarrow.Table) -> pyarrow.Table:
    """Cast every dictionary-encoded column to its value type."""
    for position, field in enumerate(table.schema):
        if pyarrow.types.is_dictionary(field.type):
            decoded = table.column(position).cast(field.type.value_type)
            table = table.set_column(position, field.with_type(field.type.value_type), decoded)
    return table


def check_column_types(table: pyarrow.Table) -> None:
    """Refuse columns of a type the proxy cannot store, naming each one."""
    refused = [
        f"column {field.name!r} of type {field.type}"
        for field in table.schema
        if field.type not in OFFSET_BYTES
        and not any(is_type(field.type) for is_type in FIXED_WIDTH_TYPES)
    ]
    if refused:
        raise ValueError(
            f"Cannot write {', '.join(refused)}. A column must be boolean, a "
            "signed integer, float32, float64, decimal128, date32, timestamp, string, binary "
            "or all null"
        )


def record_batches(table: pyarrow.Table) -> List[pyarrow.RecordBatch]:
    """Split a table into batches of about BATCH_BYTES, refusing rows over MAX_ROW_BYTES."""
    sizes = _row_bytes(table)
    if table.num_rows and sizes.max() > MAX_ROW_BYTES:
        raise ValueError(_oversized_row_message(table, int(sizes.argmax())))

    batches = []
    ends = numpy.cumsum(sizes)
    start = 0
    while start < table.num_rows:
        sent = ends[start - 1] if start else 0
        stop = max(start + 1, int(numpy.searchsorted(ends, sent + BATCH_BYTES, side="right")))
        batches += table.slice(start, stop - start).combine_chunks().to_batches()
        start = stop
    return batches


def _row_bytes(table: pyarrow.Table) -> numpy.ndarray:
    sizes = numpy.zeros(table.num_rows)
    for column in table.columns:
        sizes += _cell_bytes(column)
    return sizes


def _cell_bytes(column: pyarrow.ChunkedArray) -> numpy.ndarray:
    if column.type in OFFSET_BYTES:
        lengths = compute.binary_length(column).fill_null(0)
        return numpy.asarray(lengths) + OFFSET_BYTES[column.type]
    if types.is_null(column.type):
        return numpy.zeros(len(column))
    return numpy.full(len(column), column.type.bit_width / 8)


def _oversized_row_message(table: pyarrow.Table, row: int) -> str:
    cells = {
        name: _cell_bytes(column)[row] for name, column in zip(table.column_names, table.columns)
    }
    largest = max(cells.values())
    names = [repr(name) for name, size in cells.items() if size == largest]
    columns = f"column {names[0]}" if len(names) == 1 else f"columns {', '.join(names)}"
    return (
        f"Row {row} is {sum(cells.values()) / 2**20:.1f} MiB, over the "
        f"{MAX_ROW_BYTES / 2**20:.1f} MiB a row can be when writing a table. "
        f"Its largest value is {largest / 2**20:.1f} MiB in {columns}"
    )


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        low = value & 0x7F
        value >>= 7
        if not value:
            out.append(low)
            return bytes(out)
        out.append(low | 0x80)


def _read_varint(data: bytes, position: int) -> Tuple[int, int]:
    value = 0
    shift = 0
    while position < len(data):
        byte = data[position]
        value |= (byte & 0x7F) << shift
        position += 1
        if not byte & 0x80:
            return value, position
        shift += 7
    raise ValueError(f"The proxy reported the rows written as {data.hex()}")


def _varint_field(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _bytes_field(number: int, payload: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload
