"""Tests for writing tables through the Datasource Proxy's Flight DoPut."""

from typing import Dict, Iterator, List, NamedTuple, Tuple

import datetime
import decimal
import json
import os
import signal

import httpx
import numpy
import pandas
import pyarrow
import pytest
from pyarrow import parquet

from domino_data import data_sources as ds

MESSAGE_LIMIT = 4 << 20

GOLDEN_COMMAND = (
    "0a44747970652e676f6f676c65617069732e636f6d2f6172726f772e666c696768742e70726f746f636f"
    "6c2e73716c2e436f6d6d616e6453746174656d656e74496e6765737412700a0408011003120b6461696c"
    "795f73616c65731a09616e616c7974696373c23e1a0a13646f6d696e6f2e64617461736f757263654964"
    "1203647331c23e1b0a0f646f6d696e6f2e696645786973747312087472756e63617465c23e140a0f646f"
    "6d696e6f2e726f77436f756e74120133"
)


class Put(NamedTuple):
    """One DoPut as the proxy received it."""

    command: bytes
    table: pyarrow.Table
    batch_sizes: List[int]


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _read_varint(data: bytes, position: int) -> Tuple[int, int]:
    value, shift = 0, 0
    while True:
        byte = data[position]
        value |= (byte & 0x7F) << shift
        position += 1
        if not byte & 0x80:
            return value, position
        shift += 7


def _fields(data: bytes) -> Iterator[Tuple[int, object]]:
    position = 0
    while position < len(data):
        key, position = _read_varint(data, position)
        if key & 7 == 0:
            value, position = _read_varint(data, position)
            yield key >> 3, value
        else:
            assert key & 7 == 2
            length, position = _read_varint(data, position)
            yield key >> 3, data[position : position + length]
            position += length


def decode_command(command: bytes) -> Dict[str, object]:
    """Decode Any(CommandStatementIngest) by the field numbers of FlightSql.proto."""
    wrapper = dict(_fields(command))
    assert wrapper[1] == b"type.googleapis.com/arrow.flight.protocol.sql.CommandStatementIngest"
    decoded: Dict[str, object] = {"catalog": None, "schema": None, "options": {}}
    for number, value in _fields(wrapper[2]):
        if number == 1:
            decoded["table_definition_options"] = dict(_fields(value))
        elif number == 1000:
            entry = dict(_fields(value))
            decoded["options"][entry[1].decode()] = entry[2].decode()
        else:
            decoded[{2: "table", 3: "schema", 4: "catalog"}[number]] = value.decode()
    return decoded


def put_result(count: int) -> pyarrow.Buffer:
    """DoPutUpdateResult{record_count} as the proxy encodes it."""
    return pyarrow.py_buffer(b"\x08" + _varint(count % (1 << 64)) if count else b"")


def record_puts(flight_server) -> List[Put]:
    """Make the server keep every DoPut and answer with the count of rows it received."""
    puts: List[Put] = []

    def callback(_, descriptor, reader, writer):
        batches = [chunk.data for chunk in reader]
        puts.append(
            Put(
                descriptor.command,
                pyarrow.Table.from_batches(batches, schema=reader.schema),
                [batch.serialize().size for batch in batches],
            )
        )
        writer.write(put_result(sum(batch.num_rows for batch in batches)))

    flight_server.do_put_callback = callback
    return puts


def test_write_table_sends_the_canonical_command(flight_server):
    """The command bytes equal Go's deterministic Marshal of the same CommandStatementIngest."""
    puts = record_puts(flight_server)

    rows = ds.DataSourceClient().write_table(
        "ds1", "analytics.daily_sales", pyarrow.table({"id": [1, 2, 3]}), "truncate"
    )

    assert rows == 3
    assert puts[0].command.hex() == GOLDEN_COMMAND


@pytest.mark.parametrize(
    "mode,if_exists,extra_options",
    [
        ("fail", 1, {}),
        ("append", 2, {}),
        ("replace", 3, {}),
        ("truncate", 3, {"domino.ifExists": "truncate"}),
    ],
)
def test_write_table_maps_if_table_exists(flight_server, mode, if_exists, extra_options):
    """Each mode creates a missing table and sends its own if_exists option."""
    puts = record_puts(flight_server)

    ds.DataSourceClient().write_table("ds1", "t", pyarrow.table({"id": [1]}), mode)

    command = decode_command(puts[0].command)
    assert command["table_definition_options"] == {1: 1, 2: if_exists}
    assert command["options"] == {
        "domino.datasourceId": "ds1",
        "domino.rowCount": "1",
        **extra_options,
    }


@pytest.mark.parametrize(
    "name,catalog,schema,table",
    [
        ("daily_sales", None, None, "daily_sales"),
        ("analytics.daily_sales", None, "analytics", "daily_sales"),
        ("main.analytics.daily_sales", "main", "analytics", "daily_sales"),
        ('"My.Schema"."Daily ""Sales"""', None, '"My.Schema"', '"Daily ""Sales"""'),
        ('`a"b`.`c``d.e`', None, '"a""b"', '"c`d.e"'),
        ('main."Analytics".t', "main", '"Analytics"', "t"),
        ('analytics." daily_sales "', None, "analytics", '" daily_sales "'),
        ('"[dbo]"."[t]"', None, '"[dbo]"', '"[t]"'),
    ],
)
def test_write_table_splits_the_table_name(flight_server, name, catalog, schema, table):
    """Dots inside quotes do not split, and backtick parts arrive double-quoted."""
    puts = record_puts(flight_server)

    ds.DataSourceClient().write_table("ds1", name, pyarrow.table({"id": [1]}))

    command = decode_command(puts[0].command)
    assert (command["catalog"], command["schema"], command["table"]) == (catalog, schema, table)


@pytest.mark.parametrize(
    "name,if_table_exists",
    [
        ("a..b", "fail"),
        (".b", "fail"),
        ("a.", "fail"),
        ("a.b.c.d", "fail"),
        ('"a.b', "fail"),
        ("`a", "fail"),
        ('"a"b', "fail"),
        ('a"b"', "fail"),
        ('""', "fail"),
        ("t", "upsert"),
    ],
)
def test_write_table_rejects_bad_requests_before_sending(flight_server, name, if_table_exists):
    """A malformed name or an unknown mode never reaches the proxy."""
    puts = record_puts(flight_server)

    with pytest.raises(ds.DominoError):
        ds.DataSourceClient().write_table("ds1", name, pyarrow.table({"id": [1]}), if_table_exists)

    assert puts == []


@pytest.mark.parametrize(
    "name,message",
    [
        (
            "analytics. daily_sales",
            "Table name 'analytics. daily_sales' has spaces around 'daily_sales'. Remove them, "
            "or put the part in double quotes to use it exactly as written",
        ),
        (
            "daily_sales ",
            "Table name 'daily_sales ' has spaces around 'daily_sales'. Remove them, "
            "or put the part in double quotes to use it exactly as written",
        ),
        (
            "[dbo].[t]",
            "Table name '[dbo].[t]' has a part in brackets. Put the part in double quotes "
            "instead to use it exactly as written",
        ),
    ],
)
def test_write_table_refuses_unquoted_parts_that_would_not_mean_what_they_say(
    flight_server, name, message
):
    """Spaces around an unquoted part and SQL Server brackets ask for double quotes instead."""
    puts = record_puts(flight_server)

    with pytest.raises(ds.DominoError) as info:
        ds.DataSourceClient().write_table("ds1", name, pyarrow.table({"id": [1]}))

    assert str(info.value) == message
    assert puts == []


@pytest.mark.parametrize(
    "arguments,message",
    [
        ({"table_name": None}, "table_name must be a string, not NoneType"),
        ({"datasource_id": None}, "datasource_id must be a string, not NoneType"),
        (
            {"if_table_exists": ["fail"]},
            "if_table_exists must be one of fail, append, replace, truncate, not ['fail']",
        ),
        ({"config": "warehouse=xxl"}, "config must be a dict, not str"),
        (
            {"config": {"fetch_size": 100}},
            "config must map strings to strings, not 'fetch_size' to int",
        ),
        (
            {"credential": {"token": None}},
            "credential must map strings to strings, not 'token' to NoneType",
        ),
        ({"table": pandas.DataFrame({"id": [1]})}, "table must be a pyarrow Table, not DataFrame"),
    ],
)
def test_write_table_names_a_bad_argument(flight_server, arguments, message):
    """An argument of the wrong type fails before sending, naming the argument."""
    puts = record_puts(flight_server)
    call = {"datasource_id": "ds1", "table_name": "t", "table": pyarrow.table({"id": [1]})}

    with pytest.raises(ds.DominoError) as info:
        ds.DataSourceClient().write_table(**{**call, **arguments})

    assert str(info.value) == message
    assert puts == []


def test_write_table_sends_dictionary_columns_decoded(flight_server):
    """Dictionary-encoded columns arrive as plain columns of their value type."""
    puts = record_puts(flight_server)
    table = pyarrow.table({"color": pyarrow.array(["red", "blue", "red"]).dictionary_encode()})

    ds.DataSourceClient().write_table("ds1", "t", table)

    assert puts[0].table.equals(pyarrow.table({"color": ["red", "blue", "red"]}))


def _skewed_table() -> pyarrow.Table:
    docs = ["x"] * 20_000 + ["y" * (3 << 20)] * 3 + ["z"] * 20_000 + ["w" * 300_000] * 20
    return pyarrow.table({"id": list(range(len(docs))), "doc": docs})


def _skewed() -> Tuple[pyarrow.Table, pyarrow.Table]:
    return _skewed_table(), _skewed_table()


def _categorical() -> Tuple[pyarrow.Table, pyarrow.Table]:
    labels = [f"customer-{i:010d}" for i in range(250_000)]
    ids = list(range(250_000))
    return (
        pyarrow.table({"id": ids, "customer": pyarrow.array(labels).dictionary_encode()}),
        pyarrow.table({"id": ids, "customer": labels}),
    )


@pytest.mark.parametrize("make_tables", [_skewed, _categorical])
def test_write_table_sends_batches_under_the_message_limit(flight_server, make_tables):
    """Every batch fits the proxy's 4 MiB gRPC message, and all rows arrive in order."""
    puts = record_puts(flight_server)
    table, expected = make_tables()

    rows = ds.DataSourceClient().write_table("ds1", "t", table)

    assert rows == table.num_rows
    assert len(puts[0].batch_sizes) > 1
    assert max(puts[0].batch_sizes) < MESSAGE_LIMIT
    assert puts[0].table.equals(expected)


def _from_parquet_row_groups(table: pyarrow.Table, tmp_path) -> pyarrow.Table:
    parquet.write_table(table, tmp_path / "t.parquet", row_group_size=100)
    return parquet.read_table(tmp_path / "t.parquet")


@pytest.mark.parametrize(
    "layout",
    [
        lambda table, _: table,
        lambda table, _: pyarrow.Table.from_batches(table.to_batches(max_chunksize=1)),
        _from_parquet_row_groups,
    ],
    ids=["one chunk", "one-row chunks", "parquet row groups"],
)
def test_write_table_sends_about_one_mib_messages_whatever_the_chunks(
    flight_server, tmp_path, layout
):
    """3 MiB of rows go as three messages of about 1 MiB however the table is chunked."""
    puts = record_puts(flight_server)
    table = pyarrow.table(
        {"id": list(range(100_000)), "name": [f"customer-{i:010d}" for i in range(100_000)]}
    )

    ds.DataSourceClient().write_table("ds1", "t", layout(table, tmp_path))

    assert [round(size / 2**20, 1) for size in puts[0].batch_sizes] == [1.0, 1.0, 1.0]
    assert puts[0].table.equals(table)


def test_write_table_sends_every_type_the_proxy_stores(flight_server):
    """Columns of each type the proxy accepts arrive unchanged."""
    puts = record_puts(flight_server)
    table = pyarrow.table(
        {
            "flag": pyarrow.array([True], pyarrow.bool_()),
            "i8": pyarrow.array([-8], pyarrow.int8()),
            "i16": pyarrow.array([-16], pyarrow.int16()),
            "i32": pyarrow.array([-32], pyarrow.int32()),
            "i64": pyarrow.array([-64], pyarrow.int64()),
            "f32": pyarrow.array([0.5], pyarrow.float32()),
            "f64": pyarrow.array([0.25], pyarrow.float64()),
            "amount": pyarrow.array([decimal.Decimal("12.34")], pyarrow.decimal128(10, 2)),
            "day": pyarrow.array([datetime.date(2026, 12, 9)], pyarrow.date32()),
            "at": pyarrow.array([datetime.datetime(2026, 12, 9)], pyarrow.timestamp("us", "UTC")),
            "s": pyarrow.array(["a"], pyarrow.string()),
            "ls": pyarrow.array(["b"], pyarrow.large_string()),
            "b": pyarrow.array([b"c"], pyarrow.binary()),
            "lb": pyarrow.array([b"d"], pyarrow.large_binary()),
            "nothing": pyarrow.nulls(1),
        }
    )

    ds.DataSourceClient().write_table("ds1", "t", table)

    assert puts[0].table.equals(table)


@pytest.mark.parametrize(
    "table,message",
    [
        (
            pyarrow.Table.from_pandas(
                pandas.DataFrame({"month": pandas.period_range("2024-01", periods=3, freq="M")})
            ),
            "Cannot write column 'month' of type extension<pandas.period<ArrowPeriodType>>",
        ),
        (
            pyarrow.table({"doc": pyarrow.array([["x" * (8 << 20)]] + [[]] * 999)}),
            "Cannot write column 'doc' of type list<item: string>",
        ),
        (
            pyarrow.table(
                {
                    "id": pyarrow.array([1], pyarrow.uint64()),
                    "ok": ["a"],
                    "wait": pyarrow.array([1], pyarrow.duration("s")),
                }
            ),
            "Cannot write column 'id' of type uint64, column 'wait' of type duration[s]",
        ),
    ],
    ids=["pandas period", "list with an 8 MiB row", "uint64 and duration"],
)
def test_write_table_refuses_types_the_proxy_cannot_store(flight_server, table, message):
    """A column of any other type fails before sending, naming the column and its type."""
    puts = record_puts(flight_server)

    with pytest.raises(ds.DominoError) as info:
        ds.DataSourceClient().write_table("ds1", "t", table)

    assert str(info.value) == (
        f"{message}. A column must be boolean, a signed integer, float32, float64, decimal128, "
        "date32, timestamp, string, binary or all null"
    )
    assert puts == []


def test_write_table_rejects_an_oversized_row_by_column(flight_server):
    """A row too large for one message fails before sending and names its largest column."""
    puts = record_puts(flight_server)
    table = pyarrow.table({"id": [1, 2, 3], "doc": ["a", "b" * (4 << 20), "c"]})

    with pytest.raises(ds.DominoError, match="in column 'doc'"):
        ds.DataSourceClient().write_table("ds1", "t", table)

    assert puts == []


def test_write_table_sends_an_empty_table(flight_server):
    """A table with no rows sends its schema and a row count of zero."""
    puts = record_puts(flight_server)
    table = pyarrow.table({"id": pyarrow.array([], pyarrow.int64())})

    rows = ds.DataSourceClient().write_table("ds1", "t", table)

    assert rows == 0
    assert puts[0].table.equals(table)
    assert decode_command(puts[0].command)["options"]["domino.rowCount"] == "0"


def test_write_table_fails_when_the_proxy_fails_after_reporting_rows(flight_server):
    """A PutResult followed by an error status is a failed write."""

    def callback(_, __, reader, writer):
        reader.read_all()
        writer.write(put_result(3))
        raise pyarrow.flight.FlightServerError("commit failed")

    flight_server.do_put_callback = callback

    with pytest.raises(ds.DominoError, match="commit failed"):
        ds.DataSourceClient().write_table("ds1", "t", pyarrow.table({"id": [1, 2, 3]}))


def test_write_table_fails_when_the_proxy_fails_mid_stream(flight_server):
    """An error after some batches surfaces with the proxy's message."""

    def callback(_, __, reader, ___):
        for count, _chunk in enumerate(reader, start=1):
            if count == 2:
                raise pyarrow.flight.FlightServerError("disk full")

    flight_server.do_put_callback = callback

    with pytest.raises(ds.DominoError, match="disk full"):
        ds.DataSourceClient().write_table("ds1", "t", _skewed_table())


@pytest.mark.parametrize("reported", [0, 2, 4, -1])
def test_write_table_fails_when_the_proxy_reports_other_rows(flight_server, reported):
    """An OK status with a row count other than the table's, or -1 for unknown, is a failure."""

    def callback(_, __, reader, writer):
        reader.read_all()
        writer.write(put_result(reported))

    flight_server.do_put_callback = callback

    with pytest.raises(ds.DominoError) as info:
        ds.DataSourceClient().write_table("ds1", "t", pyarrow.table({"id": [1, 2, 3]}))

    assert str(info.value) == (
        f"The write ended without an error, but the proxy's row count is {reported}, not the 3 "
        "rows sent. Check the table before writing again"
    )


def test_write_table_lets_ctrl_c_reach_the_caller(flight_server):
    """Ctrl-C mid-upload raises KeyboardInterrupt, and the proxy refuses the short upload."""
    received = []

    def callback(_, descriptor, reader, writer):
        rows = 0
        for chunk in reader:
            if not rows:
                os.kill(os.getpid(), signal.SIGINT)
            rows += chunk.data.num_rows
        received.append(rows)
        expected = int(decode_command(descriptor.command)["options"]["domino.rowCount"])
        if rows != expected:
            raise pyarrow.flight.FlightServerError(f"received {rows} of {expected} rows")
        writer.write(put_result(rows))

    flight_server.do_put_callback = callback
    table = pyarrow.table({"doc": ["x" * 100_000] * 200})

    with pytest.raises(KeyboardInterrupt):
        ds.DataSourceClient().write_table("ds1", "t", table)

    assert 0 < received[0] < 200


def test_write_table_resends_every_row_after_unauthenticated(flight_server):
    """An unauthenticated attempt is retried with the whole table."""
    puts = record_puts(flight_server)
    record = flight_server.do_put_callback
    attempts = []
    table = _skewed_table()

    def callback(context, descriptor, reader, writer):
        attempts.append(descriptor)
        if len(attempts) == 1:
            reader.read_chunk()
            raise pyarrow.flight.FlightUnauthenticatedError("token expired")
        record(context, descriptor, reader, writer)

    flight_server.do_put_callback = callback

    rows = ds.DataSourceClient().write_table("ds1", "t", table)

    assert rows == table.num_rows
    assert len(attempts) == 2
    assert puts[0].table.equals(table)


def test_write_table_explains_an_older_proxy(flight_server):
    """A proxy without DoPut ingest reports that writes are not supported."""

    def callback(*_):
        raise NotImplementedError("DoPut is not implemented")

    flight_server.do_put_callback = callback

    with pytest.raises(ds.DominoError, match="Writing tables is not supported"):
        ds.DataSourceClient().write_table("ds1", "t", pyarrow.table({"id": [1]}))


@pytest.mark.parametrize(
    "data",
    [
        pandas.DataFrame({"id": [1, 2], "name": ["a", "b"]}, index=[10, 11]),
        pyarrow.table({"id": [1, 2], "name": ["a", "b"]}),
    ],
)
def test_write_dataframe_sends_the_datasource_overrides(
    datafx, flight_server, monkeypatch, respx_mock, data
):
    """write_dataframe sends the rows without the index, and the overrides query() sends."""
    monkeypatch.delenv("DOMINO_API_PROXY")
    monkeypatch.setenv("DOMINO_TOKEN_FILE", "tests/data/domino_jwt")
    respx_mock.get("http://domino/v4/datasource/name/snowflake").mock(
        return_value=httpx.Response(200, json=datafx("snowflake_oauth")),
    )
    puts = record_puts(flight_server)
    snowflake = ds.cast(ds.TabularDatasource, ds.DataSourceClient().get_datasource("snowflake"))
    snowflake.update(ds.SnowflakeConfig(warehouse="xxl", role="loader"))

    rows = snowflake.write_dataframe("analytics.daily_sales", data, if_table_exists="append")

    options = decode_command(puts[0].command)["options"]
    assert rows == 2
    assert puts[0].table.to_pydict() == {"id": [1, 2], "name": ["a", "b"]}
    assert options["domino.datasourceId"] == "61687566a71c0c05f92e9168"
    assert json.loads(options["domino.configOverwrites"]) == {"warehouse": "xxl", "role": "loader"}
    assert json.loads(options["domino.credentialOverwrites"]) == {"token": "token, jeton, gettone"}


def test_write_dataframe_writes_named_index_levels(flight_server):
    """Groupby keys in the index are written as columns, and an unnamed index is not."""
    puts = record_puts(flight_server)
    sales = pandas.DataFrame(
        {"region": ["EU", "EU", "US"], "day": [1, 1, 2], "amount": [1.0, 2.0, 3.0]}
    )
    datasource = ds.TabularDatasource(
        auth_type="Basic",
        client=ds.DataSourceClient(),
        config={},
        datasource_type="PostgreSQLConfig",
        identifier="ds1",
        name="warehouse",
        owner="owner",
    )

    datasource.write_dataframe("daily", sales.groupby(["region", "day"]).sum())

    assert puts[0].table.to_pydict() == {
        "region": ["EU", "US"],
        "day": [1, 2],
        "amount": [3.0, 3.0],
    }


@pytest.mark.parametrize(
    "data,message",
    [
        ([{"id": 1}], "data must be a pandas DataFrame or a pyarrow Table, not list"),
        ({"id": [1]}, "data must be a pandas DataFrame or a pyarrow Table, not dict"),
        (
            pyarrow.RecordBatchReader.from_batches(
                pyarrow.schema([("id", pyarrow.int64())]), iter([])
            ),
            "data must be a pandas DataFrame or a pyarrow Table, not RecordBatchReader",
        ),
        (pandas.DataFrame({"z": numpy.array([1j, 2j])}), "The DataFrame cannot be converted"),
        (pandas.DataFrame({"n": [2**70, 1]}), "The DataFrame cannot be converted"),
        (
            pandas.DataFrame({"s": pandas.arrays.SparseArray([0, 0, 1])}),
            "The DataFrame cannot be converted",
        ),
    ],
    ids=["list", "dict", "RecordBatchReader", "complex", "int over int64", "sparse"],
)
def test_write_dataframe_refuses_data_it_cannot_send(flight_server, data, message):
    """Data that is not a DataFrame or Table, or does not convert to Arrow, fails before sending."""
    puts = record_puts(flight_server)
    datasource = ds.TabularDatasource(
        auth_type="Basic",
        client=ds.DataSourceClient(),
        config={},
        datasource_type="PostgreSQLConfig",
        identifier="ds1",
        name="warehouse",
        owner="owner",
    )

    with pytest.raises(ds.DominoError) as info:
        datasource.write_dataframe("t", data)

    assert str(info.value).startswith(message)
    assert puts == []
