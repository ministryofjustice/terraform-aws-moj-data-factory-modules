import json
from collections.abc import Iterable

import pyarrow as pa

from dms_runtime.downstream_commit_adapter import DownstreamCommitConflict
from dms_runtime.standard_processing import DMS_FULL_LOAD_METADATA_COLUMNS


_SCALARS = {
    "boolean": (pa.bool_(), "boolean"),
    "int": (pa.int32(), "int"),
    "long": (pa.int64(), "bigint"),
    "float": (pa.float32(), "float"),
    "double": (pa.float64(), "double"),
    "string": (pa.string(), "string"),
    "bytes": (pa.binary(), "binary"),
}


def _column_type(spec, actual):
    if isinstance(spec, list):
        non_null = [member for member in spec if member != "null"]
        if len(spec) != 2 or len(non_null) != 1:
            raise ValueError("Only nullable Avro unions are supported")
        spec = non_null[0]

    if isinstance(spec, str):
        if spec == "int":
            if pa.types.is_int8(actual):
                return "tinyint"
            if pa.types.is_int16(actual):
                return "smallint"

        expected, glue_type = _SCALARS[spec]
        return glue_type if actual == expected else None

    if not isinstance(spec, dict):
        raise ValueError("Invalid Avro field type")

    base = spec["type"]
    logical = spec.get("logicalType")
    if logical is None:
        return _column_type(base, actual)
    if base == "int" and logical == "date":
        return "date" if actual == pa.date32() else None
    if base == "long" and logical in {"timestamp-millis", "timestamp-micros"}:
        if pa.types.is_timestamp(actual) and actual.unit in {"ms", "us"}:
            return "timestamp"
        return None
    if base == "long" and logical == "local-timestamp-micros":
        if (
            pa.types.is_timestamp(actual)
            and actual.unit == "us"
            and actual.tz is None
        ):
            return "timestamp"
        return None
    if base == "string" and logical == "uuid":
        return "string" if pa.types.is_string(actual) else None
    if base in {"bytes", "fixed"} and logical == "decimal":
        precision = spec["precision"]
        scale = spec.get("scale", 0)
        if (
            type(precision) is not int
            or type(scale) is not int
            or not 0 <= scale <= precision <= 38
            or precision == 0
        ):
            raise ValueError("Invalid Glue decimal precision or scale")
        if pa.types.is_decimal(actual) and (actual.precision, actual.scale) == (
            precision,
            scale,
        ):
            return f"decimal({precision},{scale})"
        return None

    raise ValueError(f"Unsupported Avro logical type {logical!r}")


def resolve_publication_columns(
    contract_bytes: bytes,
    archived_schemas: Iterable[pa.Schema],
) -> list[dict[str, str]]:
    """Check the archived schemas before returning the Glue column projection."""
    try:
        fields = json.loads(contract_bytes)["fields"]
        if not isinstance(fields, list) or not fields:
            raise ValueError("Expected a non-empty Avro fields list")
        names = [field["name"] for field in fields]
        if any(not isinstance(name, str) or not name for name in names):
            raise ValueError("Invalid contract field name")
        if len({name.lower() for name in names}) != len(names):
            raise ValueError("Contract field names collide in Glue")
    except (KeyError, TypeError, ValueError) as error:
        raise DownstreamCommitConflict("Invalid Publication contract fields") from error

    schemas = iter(archived_schemas)
    first = next(schemas, None)
    if first is None:
        raise DownstreamCommitConflict("Publication requires archived Parquet evidence")

    physical_names = first.names
    if len({name.lower() for name in physical_names}) != len(physical_names):
        raise DownstreamCommitConflict("Archived Parquet has duplicate column names")

    contract_names = set(names)
    extra = set(physical_names) - contract_names
    if contract_names - set(physical_names) or extra - DMS_FULL_LOAD_METADATA_COLUMNS:
        raise DownstreamCommitConflict("Archived Parquet columns differ from the contract")

    for schema in schemas:
        if not schema.equals(first, check_metadata=False):
            raise DownstreamCommitConflict("Archived Parquet schemas differ across files")

    columns = []
    for field in fields:
        name = field["name"]
        actual = first.field(name).type
        try:
            glue_type = _column_type(field["type"], actual)
        except (KeyError, TypeError, ValueError) as error:
            raise DownstreamCommitConflict(
                f"Unsupported contract type for Publication column {name!r}"
            ) from error
        if glue_type is None:
            raise DownstreamCommitConflict(
                f"Archived Parquet type {actual} differs from the contract for {name!r}"
            )
        columns.append({"Name": name, "Type": glue_type})

    return columns