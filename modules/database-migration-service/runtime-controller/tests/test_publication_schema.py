import json

import pyarrow as pa
import pytest

from dms_runtime.downstream_commit_adapter import DownstreamCommitConflict
from dms_runtime.publication_schema import resolve_publication_columns


def contract(*fields):
    return json.dumps({"type": "record", "fields": fields}).encode("utf-8")


def test_resolves_contract_columns_in_order():
    avro = contract(
        {"name": "id", "type": "long"},
        {"name": "name", "type": ["null", "string"]},
        {
            "name": "amount",
            "type": {
                "type": "bytes",
                "logicalType": "decimal",
                "precision": 12,
                "scale": 2,
            },
        },
    )
    schema = pa.schema([
        ("Op", pa.string()),
        ("name", pa.string()),
        ("id", pa.int64()),
        ("amount", pa.decimal128(12, 2)),
    ])

    assert resolve_publication_columns(avro, [schema, schema]) == [
        {"Name": "id", "Type": "bigint"},
        {"Name": "name", "Type": "string"},
        {"Name": "amount", "Type": "decimal(12,2)"},
    ]


@pytest.mark.parametrize(
    ("schemas", "message"),
    [
        ([], "requires archived Parquet evidence"),
        ([pa.schema([("other", pa.int64())])], "columns differ"),
        ([pa.schema([("id", pa.string())])], "type string differs"),
        (
            [pa.schema([("id", pa.int64())]), pa.schema([("id", pa.int32())])],
            "schemas differ across files",
        ),
    ],
)
def test_rejects_incompatible_archived_schemas(schemas, message):
    with pytest.raises(DownstreamCommitConflict, match=message):
        resolve_publication_columns(
            contract({"name": "id", "type": "long"}),
            schemas,
        )

@pytest.mark.parametrize(
    ("avro_type", "arrow_type", "expected"),
    [
        (
            {"type": "long", "logicalType": "local-timestamp-micros"},
            pa.timestamp("us"),
            "timestamp",
        ),
        (
            {"type": "long", "logicalType": "local-timestamp-micros"},
            pa.timestamp("us", tz="UTC"),
            None,
        ),
        (
            {"type": "long", "logicalType": "local-timestamp-micros"},
            pa.timestamp("ms"),
            None,
        ),
        (
            {"type": "string", "logicalType": "uuid"},
            pa.string(),
            "string",
        ),
        (
            {"type": "string", "logicalType": "uuid"},
            pa.binary(),
            None,
        ),
    ],
)
def test_publication_checks_local_timestamp_and_uuid_types(
    avro_type, arrow_type, expected
):
    avro = contract({"name": "value", "type": avro_type})
    schemas = [pa.schema([("value", arrow_type)])]

    if expected is None:
        with pytest.raises(DownstreamCommitConflict, match="differs from the contract"):
            resolve_publication_columns(avro, schemas)
        return

    assert resolve_publication_columns(avro, schemas) == [
        {"Name": "value", "Type": expected}
    ]

@pytest.mark.parametrize(
    ("arrow_type", "glue_type"),
    [
        (pa.int8(), "tinyint"),
        (pa.int16(), "smallint"),
        (pa.int32(), "int"),
    ],
)
def test_publication_preserves_signed_integer_width(arrow_type, glue_type):
    avro = contract({"name": "value", "type": ["null", "int"]})
    schemas = [pa.schema([("value", arrow_type)])]

    assert resolve_publication_columns(avro, schemas) == [
        {"Name": "value", "Type": glue_type}
    ]


@pytest.mark.parametrize("arrow_type", [pa.int64(), pa.uint16()])
def test_publication_rejects_incompatible_avro_int_width(arrow_type):
    avro = contract({"name": "value", "type": "int"})
    schemas = [pa.schema([("value", arrow_type)])]

    with pytest.raises(DownstreamCommitConflict, match="differs from the contract"):
        resolve_publication_columns(avro, schemas)