import hashlib
import json
from dataclasses import asdict
from io import BytesIO
from unittest.mock import Mock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dms_runtime.downstream_commit_adapter import DownstreamCommitConflict
from dms_runtime.publication_component import CatalogueRegistration
from dms_runtime.publication_schema_reader import PublicationSchemaReader
from ingestion_registry.references import S3ObjectReference


@pytest.fixture
def setup_reader():
    owner = "110695445580"
    client = Mock()
    objects = {}

    def store(bucket, key, version, raw):
        objects[(bucket, key, version)] = raw
        return S3ObjectReference(
            bucket_name=bucket,
            object_key=key,
            version_id=version,
            sha256=hashlib.sha256(raw).hexdigest(),
        )

    def get_object(*, Bucket, Key, VersionId, ExpectedBucketOwner):
        assert ExpectedBucketOwner == owner
        return {
            "VersionId": VersionId,
            "Body": BytesIO(objects[(Bucket, Key, VersionId)]),
        }

    client.get_object.side_effect = get_object
    contract = store(
        "contract-bucket",
        "contracts/contract.avsc",
        "contract-version",
        b'{"type":"record","fields":[{"name":"id","type":"long"}]}',
    )
    parquet = pa.BufferOutputStream()
    pq.write_table(pa.table({"id": pa.array([1], type=pa.int64())}), parquet)
    archived = store(
        "history-bucket",
        "history/version=3/LOAD00000001.parquet",
        "archive-version",
        parquet.getvalue().to_pybytes(),
    )

    def make_registration(archive=archived):
        location = "s3://history-bucket/history/version=3/"
        commit = store(
            "history-bucket",
            "history/commits/history-operation/commit.json",
            "commit-version",
            json.dumps({
                "ingestion_id": "ingestion-one",
                "output": {
                    "history_location": location,
                    "contract": asdict(contract),
                    "objects": [{"archived": asdict(archive)}],
                },
            }).encode("utf-8"),
        )
        return CatalogueRegistration(
            database="publication_dev",
            table="example_v3",
            ingestion_id="ingestion-one",
            operation_id="publication-operation",
            request_fingerprint="a" * 64,
            history_location=location,
            history_commit=commit,
            contract=contract,
        )

    reader = PublicationSchemaReader(
        client=client,
        history_bucket="history-bucket",
        history_bucket_owner=owner,
        history_prefix="history/",
        contract_bucket="contract-bucket",
        contract_bucket_owner=owner,
        contract_prefix="contracts/",
        max_archive_bytes=1024 * 1024,
    )
    return reader, make_registration, archived, objects, client


def test_reads_exact_pinned_versions_and_resolves_glue_columns(setup_reader):
    reader, make_registration, _, _, client = setup_reader

    assert reader(make_registration()) == [{"Name": "id", "Type": "bigint"}]
    assert [
        call.kwargs["VersionId"] for call in client.get_object.call_args_list
    ] == ["commit-version", "contract-version", "archive-version"]


def test_rejects_archive_outside_committed_location_before_reading_it(setup_reader):
    reader, make_registration, archived, _, client = setup_reader
    outside = S3ObjectReference(
        **{**asdict(archived), "object_key": "history/version=4/LOAD00000001.parquet"}
    )

    with pytest.raises(DownstreamCommitConflict, match="outside"):
        reader(make_registration(outside))

    assert client.get_object.call_count == 1


def test_rejects_archived_bytes_that_differ_from_commit(setup_reader):
    reader, make_registration, archived, objects, _ = setup_reader
    objects[(archived.bucket_name, archived.object_key, archived.version_id)] = b"changed"

    with pytest.raises(DownstreamCommitConflict, match="checksum does not match"):
        reader(make_registration())