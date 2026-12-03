from copy import deepcopy
from dataclasses import replace

import pytest
from botocore.exceptions import ClientError
from unittest.mock import Mock

from dms_runtime.downstream_commit_adapter import DownstreamCommitConflict
from dms_runtime.glue_publication_catalogue import GluePublicationCatalogue
from dms_runtime.publication_component import (
    CatalogueEntryExists,
    CatalogueRegistration,
    PublicationTarget,
)
from ingestion_registry.references import S3ObjectReference


class FakeGlue:
    def __init__(self):
        self.table = None
        self.lose_create_response = False
        self.create_calls = 0

    def create_table(self, *, CatalogId, DatabaseName, TableInput):
        self.create_calls += 1
        assert CatalogId == "110695445580"
        assert DatabaseName == "publication_dev"

        if self.table is not None:
            raise ClientError(
                {"Error": {"Code": "AlreadyExistsException"}},
                "CreateTable",
            )

        self.table = {"DatabaseName": DatabaseName, **deepcopy(TableInput)}
        if self.lose_create_response:
            raise TimeoutError("Glue committed the table before the timeout")

    def get_table(self, *, CatalogId, DatabaseName, Name):
        assert CatalogId == "110695445580"
        assert DatabaseName == "publication_dev"
        assert Name == "history_example"

        if self.table is None:
            raise ClientError(
                {"Error": {"Code": "EntityNotFoundException"}},
                "GetTable",
            )

        return {"Table": deepcopy(self.table)}


@pytest.fixture
def registration():
    return CatalogueRegistration(
        database="publication_dev",
        table="history_example",
        ingestion_id="ingestion-1",
        operation_id="operation-1",
        request_fingerprint="a" * 64,
        history_location="s3://history-bucket/history/data/operation-1/",
        history_commit=S3ObjectReference(
            bucket_name="history-bucket",
            object_key="history/commits/operation-1/commit.json",
            version_id="history-version",
            sha256="b" * 64,
        ),
        contract=S3ObjectReference(
            bucket_name="contract-bucket",
            object_key="contracts/contract.avsc",
            version_id="contract-version",
            sha256="c" * 64,
        ),
    )


@pytest.fixture
def glue():
    return FakeGlue()


@pytest.fixture
def catalogue(glue, registration):
    return GluePublicationCatalogue(
        client=glue,
        catalog_id="110695445580",
        database=registration.database,
        table=registration.table,
        resolve_columns=lambda _: [{"Name": "id", "Type": "bigint"}],
    )


def test_create_and_read_registration(glue, catalogue, registration):
    assert catalogue.read(
        database=registration.database, table=registration.table
    ) is None

    catalogue.create(registration)

    assert catalogue.read(
        database=registration.database, table=registration.table
    ) == registration
    assert glue.table["StorageDescriptor"]["Location"] == registration.history_location
    assert glue.table["StorageDescriptor"]["Columns"] == [
        {"Name": "id", "Type": "bigint"}
    ]

    with pytest.raises(CatalogueEntryExists):
        catalogue.create(registration)


def test_publication_lookup_recovers_after_lost_create_response(
    glue, catalogue, registration, monkeypatch
):
    target = PublicationTarget(
        client=None,
        catalogue=catalogue,
        history_bucket="history-bucket",
        history_bucket_owner="110695445580",
        history_prefix="history/",
        database=registration.database,
        table=registration.table,
    )
    monkeypatch.setattr(target, "_registration", lambda *_: registration)

    request = {
        "operation_id": registration.operation_id,
        "request_fingerprint": registration.request_fingerprint,
        "request": {},
    }

    glue.lose_create_response = True
    with pytest.raises(TimeoutError):
        target.commit(**request)

    recovered = target.lookup(**request)
    assert recovered is not None
    assert recovered.result_reference["history_commit_id"] == (
        registration.history_commit.sha256
    )
    assert glue.create_calls == 1
    assert target.commit(**request) == recovered

    monkeypatch.setattr(
        target,
        "_registration",
        lambda *_: replace(registration, ingestion_id="different-ingestion"),
    )
    with pytest.raises(DownstreamCommitConflict, match="differs"):
        target.lookup(**request)


def test_rejects_table_with_changed_storage_location(
    glue, catalogue, registration
):
    catalogue.create(registration)
    glue.table["StorageDescriptor"]["Location"] = "s3://other-bucket/data/"

    with pytest.raises(DownstreamCommitConflict, match="differs"):
        catalogue.read(database=registration.database, table=registration.table)


def test_rejects_target_outside_configured_table(catalogue):
    with pytest.raises(DownstreamCommitConflict, match="outside"):
        catalogue.read(database="publication_dev", table="another_table")

def test_rejects_table_with_changed_parquet_column_access(
    glue, catalogue, registration
):
    catalogue.create(registration)
    serde = glue.table["StorageDescriptor"]["SerdeInfo"]
    assert serde["Parameters"]["parquet.column.index.access"] == "false"

    serde["Parameters"]["parquet.column.index.access"] = "true"

    with pytest.raises(DownstreamCommitConflict, match="differs"):
        catalogue.read(
            database=registration.database,
            table=registration.table,
        )

def test_read_back_reuses_verified_columns_and_checks_fresh_glue_table(
    glue, catalogue, registration, monkeypatch
):
    resolve_columns = Mock(
        return_value=[{"Name": "id", "Type": "bigint"}]
    )
    monkeypatch.setattr(catalogue, "_resolve_columns", resolve_columns)

    catalogue.create(registration)
    assert catalogue.read(
        database=registration.database,
        table=registration.table,
    ) == registration
    resolve_columns.assert_called_once_with(registration)

    glue.table["StorageDescriptor"]["Columns"][0]["Type"] = "string"

    with pytest.raises(DownstreamCommitConflict, match="differs"):
        catalogue.read(
            database=registration.database,
            table=registration.table,
        )

    resolve_columns.assert_called_once_with(registration)