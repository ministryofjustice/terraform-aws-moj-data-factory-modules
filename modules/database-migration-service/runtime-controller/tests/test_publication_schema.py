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