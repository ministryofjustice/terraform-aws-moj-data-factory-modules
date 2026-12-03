import json
from collections.abc import Iterator
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from dms_runtime.downstream_commit_adapter import DownstreamCommitConflict
from dms_runtime.processing_inputs import (
    MAX_CONTRACT_BYTES,
    ProcessingInputError,
    read_pinned_input,
)
from dms_runtime.processing_result_store import MAX_RESULT_BYTES
from dms_runtime.publication_component import CatalogueRegistration
from dms_runtime.publication_schema import resolve_publication_columns
from ingestion_registry.references import S3ObjectReference


class PublicationSchemaReader:
    def __init__(
        self,
        *,
        client: Any,
        history_bucket: str,
        history_bucket_owner: str,
        history_prefix: str,
        contract_bucket: str,
        contract_bucket_owner: str,
        contract_prefix: str,
        max_archive_bytes: int,
    ) -> None:
        for prefix in (history_prefix, contract_prefix):
            if not prefix or prefix.startswith("/") or not prefix.endswith("/"):
                raise ValueError("Publication prefixes must be relative and end with '/'")
        if type(max_archive_bytes) is not int or max_archive_bytes < 1:
            raise ValueError("Publication requires a positive archive byte limit")

        self._client = client
        self._history_bucket = history_bucket
        self._history_owner = history_bucket_owner
        self._history_prefix = history_prefix
        self._contract_bucket = contract_bucket
        self._contract_owner = contract_bucket_owner
        self._contract_prefix = contract_prefix
        self._max_archive_bytes = max_archive_bytes

    def __call__(
        self, registration: CatalogueRegistration
    ) -> list[dict[str, str]]:
        commit = registration.history_commit
        contract = registration.contract
        self._require_scope(
            commit,
            bucket=self._history_bucket,
            prefix=f"{self._history_prefix}commits/",
        )
        self._require_scope(
            contract,
            bucket=self._contract_bucket,
            prefix=self._contract_prefix,
        )

        history_root = f"s3://{self._history_bucket}/"
        if not registration.history_location.startswith(history_root):
            raise DownstreamCommitConflict("Publication History location has the wrong bucket")

        data_prefix = registration.history_location.removeprefix(history_root)
        if (
            not data_prefix.startswith(self._history_prefix)
            or data_prefix == self._history_prefix
            or not data_prefix.endswith("/")
            or data_prefix.startswith(f"{self._history_prefix}commits/")
        ):
            raise DownstreamCommitConflict("Publication History location is outside its data scope")

        commit_bytes = self._read(
            commit, owner=self._history_owner, limit=MAX_RESULT_BYTES,
            label="History commit",
        )
        try:
            document = json.loads(commit_bytes)
            output = document["output"]
            if (
                document["ingestion_id"] != registration.ingestion_id
                or output["history_location"] != registration.history_location
                or S3ObjectReference(**output["contract"]) != contract
            ):
                raise ValueError("History commit does not match the registration")

            objects = output["objects"]
            if not isinstance(objects, list) or not objects:
                raise ValueError("History commit has no archived objects")
            archived = [
                S3ObjectReference(**entry["archived"]) for entry in objects
            ]
        except (KeyError, TypeError, ValueError, RecursionError) as error:
            raise DownstreamCommitConflict(
                "Invalid History evidence for Publication schema resolution"
            ) from error

        if len({reference.object_key for reference in archived}) != len(archived):
            raise DownstreamCommitConflict("History evidence contains duplicate archive keys")

        for reference in archived:
            self._require_scope(
                reference, bucket=self._history_bucket, prefix=data_prefix
            )
            if not reference.object_key.endswith(".parquet"):
                raise DownstreamCommitConflict("History evidence contains a non-Parquet object")

        contract_bytes = self._read(
            contract, owner=self._contract_owner, limit=MAX_CONTRACT_BYTES,
            label="Publication contract",
        )
        return resolve_publication_columns(
            contract_bytes, self._archived_schemas(archived)
        )

    def _archived_schemas(
        self, references: list[S3ObjectReference]
    ) -> Iterator[pa.Schema]:
        remaining = self._max_archive_bytes

        for reference in references:
            raw = self._read(
                reference, owner=self._history_owner, limit=remaining,
                label="Archived Parquet",
            )
            remaining -= len(raw)
            try:
                schema = pq.read_schema(pa.BufferReader(raw))
            except (pa.ArrowInvalid, OSError) as error:
                raise DownstreamCommitConflict(
                    "Archived object has an unreadable Parquet schema"
                ) from error
            del raw
            yield schema

    def _read(
        self, reference: S3ObjectReference, *, owner: str, limit: int, label: str
    ) -> bytes:
        if limit < 1:
            raise DownstreamCommitConflict(f"{label} exceeds its Publication byte limit")
        try:
            return read_pinned_input(
                self._client,
                reference,
                owner=owner,
                limit=limit,
                label=label,
                size_error=f"{label} exceeds its Publication byte limit",
            )
        except ProcessingInputError as error:
            raise DownstreamCommitConflict(str(error)) from error

    @staticmethod
    def _require_scope(
        reference: S3ObjectReference, *, bucket: str, prefix: str
    ) -> None:
        if reference.bucket_name != bucket or not reference.object_key.startswith(prefix):
            raise DownstreamCommitConflict(
                "Publication object is outside its configured S3 scope"
            )