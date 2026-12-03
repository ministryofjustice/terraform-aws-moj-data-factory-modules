from collections.abc import Callable
from dataclasses import asdict
import json
from typing import Any

from botocore.exceptions import ClientError

from dms_runtime.downstream_commit_adapter import DownstreamCommitConflict
from dms_runtime.publication_component import (
    CatalogueEntryExists,
    CatalogueRegistration,
)
from ingestion_registry.references import S3ObjectReference


_REGISTRATION_PARAMETER = "hmpps.publication.registration.v1"


class GluePublicationCatalogue:
    def __init__(
        self,
        *,
        client: Any,
        catalog_id: str,
        database: str,
        table: str,
        resolve_columns: Callable[
            [CatalogueRegistration], list[dict[str, str]]
        ],
    ) -> None:
        self._client = client
        self._catalog_id = catalog_id
        self._database = database
        self._table = table
        self._resolve_columns = resolve_columns
        self._cached_columns: (
            tuple[CatalogueRegistration, list[dict[str, str]]] | None
        ) = None

    def create(self, registration: CatalogueRegistration) -> None:
        self._check_name(registration.database, registration.table)
        storage = self._storage_descriptor(registration)
        metadata = json.dumps(
            asdict(registration),
            sort_keys=True,
            separators=(",", ":"),
        )

        try:
            self._client.create_table(
                CatalogId=self._catalog_id,
                DatabaseName=self._database,
                TableInput={
                    "Name": self._table,
                    "TableType": "EXTERNAL_TABLE",
                    "Parameters": {
                        "EXTERNAL": "TRUE",
                        "classification": "parquet",
                        _REGISTRATION_PARAMETER: metadata,
                    },
                    "PartitionKeys": [],
                    "StorageDescriptor": storage,
                },
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "AlreadyExistsException":
                raise CatalogueEntryExists(self._table) from error
            raise

    def read(
        self, *, database: str, table: str
    ) -> CatalogueRegistration | None:
        self._check_name(database, table)

        try:
            existing = self._client.get_table(
                CatalogId=self._catalog_id,
                DatabaseName=database,
                Name=table,
            )["Table"]
        except ClientError as error:
            if error.response["Error"]["Code"] == "EntityNotFoundException":
                return None
            raise

        try:
            metadata = json.loads(
                existing["Parameters"][_REGISTRATION_PARAMETER]
            )
            metadata["history_commit"] = S3ObjectReference(
                **metadata["history_commit"]
            )
            metadata["contract"] = S3ObjectReference(**metadata["contract"])
            registration = CatalogueRegistration(**metadata)
        except (KeyError, TypeError, ValueError) as error:
            raise DownstreamCommitConflict(
                "Existing Glue table has invalid Publication metadata"
            ) from error

        self._check_name(registration.database, registration.table)
        expected = self._storage_descriptor(registration)
        actual = existing.get("StorageDescriptor") or {}
        actual_serde = actual.get("SerdeInfo") or {}

        if (
            existing.get("Name") != table
            or existing.get("DatabaseName") != database
            or existing.get("TableType") != "EXTERNAL_TABLE"
            or existing.get("PartitionKeys")
            or any(
                actual.get(field) != expected[field]
                for field in ("Columns", "Location", "InputFormat", "OutputFormat")
            )
            or actual_serde.get("SerializationLibrary")
            != expected["SerdeInfo"]["SerializationLibrary"]
            or (actual_serde.get("Parameters") or {})
            != expected["SerdeInfo"]["Parameters"]
        ):
            raise DownstreamCommitConflict(
                "Existing Glue table differs from its Publication registration"
            )

        return registration

    def _check_name(self, database: str, table: str) -> None:
        if (database, table) != (self._database, self._table):
            raise DownstreamCommitConflict(
                "Glue table is outside the configured Publication target"
            )

    def _storage_descriptor(
        self, registration: CatalogueRegistration
    ) -> dict[str, Any]:
        if self._cached_columns is None or self._cached_columns[0] != registration:
            columns = self._resolve_columns(registration)
            if not columns:
                raise DownstreamCommitConflict(
                    "Publication requires a verified Parquet schema"
                )
            self._cached_columns = (registration, columns)

        _, columns = self._cached_columns

        return {
            "Columns": [dict(column) for column in columns],
            "Location": registration.history_location,
            "InputFormat": (
                "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
            ),
            "OutputFormat": (
                "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
            ),
            "SerdeInfo": {
                "SerializationLibrary": (
                    "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
                ),
                "Parameters": {"parquet.column.index.access": "false"},
            },
        }