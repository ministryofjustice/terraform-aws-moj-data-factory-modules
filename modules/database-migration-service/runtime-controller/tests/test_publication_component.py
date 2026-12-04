import hashlib
import json
from dataclasses import asdict, replace
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError

from dms_runtime import publication_bootstrap
from dms_runtime.batch_downstream import BatchPrerequisiteMissing
from dms_runtime.downstream_commit_adapter import (
    DownstreamCommitAdapter,
    DownstreamCommitConflict,
)
from dms_runtime.downstream_context import build_downstream_context
from dms_runtime.ownership import RuntimeScopeDenied
from dms_runtime.publication_component import PublicationTarget
from dms_runtime.publication_handler import PublicationHandler
from dms_runtime.raw_history_component import RawHistoryTarget
from test_processing_inputs import pinned_inputs as pinned_inputs


def fingerprint(document):
    return hashlib.sha256(
        json.dumps(
            document,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


@pytest.fixture(params=[False, True], ids=["legacy-history", "versioned-history"])
def publication_setup(pinned_inputs, request):
    verifier, history_request, _, _, _ = pinned_inputs
    history_request["deployment"]["table"] = {
        **history_request["deployment"]["table"],
        "contract": {
            "namespace": "uk.gov.justice.contracts",
            "strategy": "generate_if_missing",
        },
        "history_profile": "standard",
        "processing_profile": "standard",
        "publication_profile": "sandbox",
    }
    table_identity = None

    if request.param:
        deployment = history_request["deployment"]
        deployment.update(
            environment="development",
            configuration_revision="a" * 64,
            artifact_revision="b" * 64,
        )
        table_identity = {
            "environment": deployment["environment"],
            "source": deployment["source"],
            "database_name": deployment["database_name"],
            "schema_name": deployment["table"]["schema_name"],
            "table_name": deployment["table"]["table_name"],
        }

        contract = history_request["contract"]
        contract.update(
            contract_id="contract-one",
            contract_fingerprint="c" * 64,
            approval_bucket_name=contract["contract_bucket_name"],
            approval_object_key="approvals/contract-one.json",
            approval_object_version_id="approval-version",
            approval_object_sha256="d" * 64,
        )

        ingestion_id = history_request["ingestion_id"]
        history_request["execution_context"] = build_downstream_context(
            ingestion_id=ingestion_id,
            metadata={
                "ingestion_id": ingestion_id,
                "ingestion_version": 3,
                "operation": "REINGESTION",
                "table_identity": table_identity,
                "configuration_revision": deployment["configuration_revision"],
                "artifact_revision": deployment["artifact_revision"],
                "extraction_generation": deployment["extraction_generation"],
            },
            deployment=deployment,
            contract_stage={
                "ingestion_id": ingestion_id,
                "stage": "CONTRACT",
                "status": "SUCCEEDED",
                "result_reference": contract,
            },
        )

    s3 = boto3.client("s3", region_name="us-east-1")
    owner = boto3.client("sts").get_caller_identity()["Account"]
    bucket = "publication-history-test"
    s3.create_bucket(Bucket=bucket)
    s3.put_bucket_versioning(
        Bucket=bucket,
        VersioningConfiguration={"Status": "Enabled"},
    )

    history_id = fingerprint(
        {
            "ingestion_id": history_request["ingestion_id"],
            "stage": "HISTORY_BASELINE",
        }
    )
    history = RawHistoryTarget(
        client=s3,
        verifier=verifier,
        raw_bucket_owner=owner,
        history_bucket=bucket,
        history_bucket_owner=owner,
        history_prefix="history/",
        table_identity=table_identity,
        max_batch_bytes=1024,
    ).commit(
        operation_id=history_id,
        request_fingerprint=fingerprint(history_request),
        request=history_request,
    )
    evidence = history.result_reference

    publication_request = {
        "ingestion_id": history_request["ingestion_id"],
        "deployment": history_request["deployment"],
        "contract": history_request["contract"],
        "history_location": evidence["history_location"],
        "history_commit_id": evidence["commit_id"],
        "history_commit": {
            field: evidence[field]
            for field in ("bucket_name", "object_key", "version_id", "sha256")
        },
    }
    if request.param:
        publication_request["execution_context"] = history_request[
            "execution_context"
        ]
        assert evidence["history_location"] == f"s3://{bucket}/history/version=3/"

    operation_id = fingerprint(
        {
            "ingestion_id": history_request["ingestion_id"],
            "stage": "PUBLICATION",
        }
    )
    arguments = {
        "operation_id": operation_id,
        "request_fingerprint": fingerprint(publication_request),
        "request": publication_request,
    }
    table = boto3.resource("dynamodb", region_name="eu-west-2").create_table(
        TableName="publication-intents",
        KeySchema=[{"AttributeName": "operation_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "operation_id", "AttributeType": "S"}
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    catalogue = Mock()
    catalogue.read.return_value = None

    def build_adapter():
        return DownstreamCommitAdapter(
            table=table,
            component="publication",
            target=PublicationTarget(
                client=s3,
                catalogue=catalogue,
                history_bucket=bucket,
                history_bucket_owner=owner,
                history_prefix="history/",
                database="example_history",
                table="example_v1",
            ),
        )

    return build_adapter, catalogue, arguments


def test_publication_recovers_catalogue_write_after_lost_response(
    publication_setup,
):
    build_adapter, catalogue, arguments = publication_setup
    committed = {}

    def create(registration):
        committed[(registration.database, registration.table)] = registration
        raise TimeoutError("Catalogue response lost")

    def read(*, database, table):
        return committed.get((database, table))

    catalogue.create.side_effect = create
    catalogue.read.side_effect = read

    with pytest.raises(TimeoutError, match="Catalogue response lost"):
        build_adapter().submit(**arguments)

    recovered = build_adapter().lookup(operation_id=arguments["operation_id"])

    assert recovered is not None
    assert recovered.result_reference["glue_table"] == "example_v1"
    registration = catalogue.create.call_args.args[0]
    assert asdict(registration.history_commit) == arguments["request"][
        "history_commit"
    ]
    assert recovered.result_reference["history_commit_id"] == (
        registration.history_commit.sha256
    )
    catalogue.create.assert_called_once()
    assert catalogue.read.call_count == 2
    catalogue.read.assert_called_with(
        database="example_history",
        table="example_v1",
    )


def test_publication_rejects_bad_history_checksum_before_catalogue_write(
    publication_setup,
):
    build_adapter, catalogue, arguments = publication_setup
    request = arguments["request"]
    changed = {
        **request,
        "history_commit_id": "0" * 64,
        "history_commit": {**request["history_commit"], "sha256": "0" * 64},
    }

    with pytest.raises(DownstreamCommitConflict, match="checksum differs"):
        build_adapter().submit(
            operation_id=arguments["operation_id"],
            request_fingerprint=fingerprint(changed),
            request=changed,
        )

    catalogue.create.assert_not_called()
    catalogue.read.assert_not_called()

@pytest.mark.parametrize(
    "publication_setup", [False], indirect=True, ids=["legacy-history"]
)
def test_publication_rejects_wrong_history_table_before_catalogue_write(
    publication_setup,
):
    build_adapter, catalogue, arguments = publication_setup
    request = arguments["request"]
    deployment = request["deployment"]
    changed = {
        **request,
        "deployment": {
            **deployment,
            "table": {
                **deployment["table"],
                "table_name": "different_table",
            },
        },
    }

    with pytest.raises(
        DownstreamCommitConflict,
        match="History commit does not match the pinned Publication request",
    ):
        build_adapter().submit(
            operation_id=arguments["operation_id"],
            request_fingerprint=fingerprint(changed),
            request=changed,
        )

    catalogue.create.assert_not_called()
    catalogue.read.assert_not_called()


def test_publication_rejects_conflicting_catalogue_registration(
    publication_setup,
):
    build_adapter, catalogue, arguments = publication_setup

    def create(registration):
        catalogue.read.return_value = replace(
            registration, operation_id="another-operation"
        )

    catalogue.create.side_effect = create

    with pytest.raises(DownstreamCommitConflict, match="registration differs"):
        build_adapter().submit(**arguments)

    catalogue.create.assert_called_once()


def test_publication_handler_recovers_after_lost_catalogue_response(
    publication_setup,
):
    build_adapter, catalogue, arguments = publication_setup
    request = arguments["request"]
    if "execution_context" not in request:
        pytest.skip("The deployed Publication receiver requires execution context")

    adapter = build_adapter()
    check_scope = Mock()
    handler = PublicationHandler(
        table=adapter._table,
        resolve_target=lambda _: adapter._target,
        check_scope=check_scope,
    )
    registration = None

    def create(value):
        nonlocal registration
        registration = value
        raise TimeoutError("Catalogue response lost")

    catalogue.create.side_effect = create
    catalogue.read.side_effect = lambda **_: registration

    lookup = {
        "request_version": 1,
        "action": "lookup_publication",
        "operation_id": arguments["operation_id"],
    }
    assert handler.handle(lookup)["status"] == "NOT_FOUND"
    check_scope.assert_not_called()

    with pytest.raises(TimeoutError, match="Catalogue response lost"):
        handler.handle({
            "request_version": 1,
            "action": "submit_publication",
            **arguments,
        })

    recovered = handler.handle(lookup)
    assert recovered["status"] == "SUCCEEDED"
    assert recovered["result_reference"]["history_commit_id"] == (
        request["history_commit_id"]
    )
    assert recovered["result_reference"]["glue_table"] == "example_v1"
    catalogue.create.assert_called_once()
    assert check_scope.call_count == 2
    check_scope.assert_called_with(request)


@pytest.mark.parametrize(
    ("failure", "expected_error", "message"),
    [
        (None, None, None),
        ("binding", RuntimeScopeDenied, "pinned profile and Lambda version"),
        ("history", RuntimeScopeDenied, "committed History evidence"),
        ("processing", BatchPrerequisiteMissing, "PROCESSING has not succeeded"),
        (
            "reconciliation",
            BatchPrerequisiteMissing,
            "RECONCILIATION has not succeeded",
        ),
    ],
)
def test_publication_bootstrap_checks_registry_scope(
    publication_setup, monkeypatch, failure, expected_error, message,
):
    _, _, arguments = publication_setup
    original = arguments["request"]
    if "execution_context" not in original:
        pytest.skip("The deployed Publication receiver requires execution context")

    account = "110695445580"
    arn = (
        f"arn:aws:lambda:eu-west-2:{account}:"
        "function:publication-sandbox:7"
    )
    profile = "standard"
    deployment = {
        **original["deployment"],
        "table": {**original["deployment"]["table"], "publication_profile": profile},
        "component_bindings": {
            "publication": {"profile": profile, "kind": "lambda", "arn": arn},
        },
    }
    publication_request = {**original, "deployment": deployment}
    context = publication_request["execution_context"]

    pinned_deployment = deployment
    if failure == "binding":
        pinned_deployment = {
            **deployment,
            "component_bindings": {
                "publication": {
                    "profile": profile,
                    "kind": "lambda",
                    "arn": arn.removesuffix(":7") + ":6",
                },
            },
        }
        publication_request["deployment"] = pinned_deployment

    lookup = Mock()
    lookup.resolve.return_value = pinned_deployment
    lookup.resolve_publication_receiver.return_value = (
        pinned_deployment["component_bindings"]["publication"]
    )
    monkeypatch.setattr(
        publication_bootstrap, "DownstreamComponentLookup", Mock(return_value=lookup)
    )
    monkeypatch.setattr(
        publication_bootstrap, "read_downstream_context", Mock(return_value=context)
    )

    history = {
        "kind": "raw-history-commit",
        "commit_id": publication_request["history_commit_id"],
        "history_location": publication_request["history_location"],
        **publication_request["history_commit"],
    }
    if failure == "history":
        history["version_id"] = "different-version"

    stages = {
        "PROCESSING": {
            "status": "SUCCEEDED",
            "result_reference": {"kind": "processing-result"},
        },
        "HISTORY_BASELINE": {"status": "SUCCEEDED", "result_reference": history},
    }
    if failure == "processing":
        del stages["PROCESSING"]

    progress = Mock()
    progress.read_stage.side_effect = lambda *, ingestion_id, stage: stages.get(stage)
    monkeypatch.setattr(
        publication_bootstrap, "IngestionProgress", Mock(return_value=progress)
    )
    monkeypatch.setattr(
        publication_bootstrap,
        "PublicationSchemaReader",
        Mock(return_value=lambda _: [{"Name": "id", "Type": "bigint"}]),
    )

    s3 = boto3.client("s3", region_name="us-east-1")
    owner = boto3.client("sts").get_caller_identity()["Account"]
    operations = boto3.resource("dynamodb", region_name="eu-west-2").Table(
        "publication-intents"
    )
    glue = Mock()
    created = {}

    def create_table(*, CatalogId, DatabaseName, TableInput):
        created.update(DatabaseName=DatabaseName, **TableInput)

    def get_table(*, CatalogId, DatabaseName, Name):
        if not created:
            raise ClientError(
                {"Error": {"Code": "EntityNotFoundException"}},
                "GetTable",
            )
        return {"Table": created}

    glue.create_table.side_effect = create_table
    glue.get_table.side_effect = get_table

    handler = publication_bootstrap.build_handler(
        registry=Mock(),
        base_lookup=Mock(),
        operations=operations,
        s3=s3,
        glue=glue,
        account_id=account,
        invoked_function_arn=arn,
        settings={
            "table_identity": context["table_identity"],
            "profile": profile,
            "glue_database": "example_history",
            "history": {
                "bucket_name": history["bucket_name"],
                "bucket_owner": owner,
                "prefix": "history/",
            },
            "contract": {
                "bucket_name": publication_request["contract"]["contract_bucket_name"],
                "bucket_owner": owner,
                "prefix": "contracts/",
            },
            "max_archive_bytes": 1024,
            "reconciliation_required": failure == "reconciliation",
        },
    )
    event = {
        "request_version": 1,
        "action": "submit_publication",
        "operation_id": arguments["operation_id"],
        "request_fingerprint": fingerprint(publication_request),
        "request": publication_request,
    }

    if expected_error is not None:
        with pytest.raises(expected_error, match=message):
            handler.handle(event)
        glue.create_table.assert_not_called()
        glue.get_table.assert_not_called()
        return

    result = handler.handle(event)

    assert result["status"] == "SUCCEEDED"
    assert result["result_reference"]["glue_database"] == "example_history"
    assert result["result_reference"]["glue_table"].endswith("_v3")
    assert created["StorageDescriptor"]["Location"] == history["history_location"]
    glue.create_table.assert_called_once()