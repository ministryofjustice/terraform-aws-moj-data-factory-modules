import hashlib
import json
import re
from collections.abc import Mapping


_IDENTITY_FIELDS = (
    "environment",
    "source",
    "database_name",
    "schema_name",
    "table_name",
)
_MAX_NAME_LENGTH = 255


def resolve_publication_table_name(
    table_identity: Mapping[str, str],
    ingestion_version: int,
) -> str:
    if type(ingestion_version) is not int or ingestion_version < 1:
        raise ValueError("Publication requires a positive ingestion version")

    identity = [table_identity.get(field) for field in _IDENTITY_FIELDS]
    if any(not isinstance(value, str) or not value.strip() for value in identity):
        raise ValueError("Publication requires a complete table identity")

    source = table_identity["source"]
    table = table_identity["table_name"]
    readable = re.sub(r"[^a-z0-9]+", "_", f"{source}_{table}".lower()).strip("_")
    digest = hashlib.sha256(
        json.dumps(identity, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    suffix = f"_{digest}_v{ingestion_version}"

    prefix = "history_"
    available = _MAX_NAME_LENGTH - len(prefix) - len(suffix)
    if available < 1:
        raise ValueError("Ingestion version is too long for a Glue table name")

    return f"{prefix}{readable[:available].rstrip('_') or 't'}{suffix}"