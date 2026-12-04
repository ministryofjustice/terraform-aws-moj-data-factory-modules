import json
import re
from functools import lru_cache
from os import environ

import boto3

from dms_runtime.batch_downstream import BatchDownstream
from dms_runtime.downstream_binding_lookup import DownstreamComponentLookup
from dms_runtime.downstream_context import read_downstream_context
from dms_runtime.glue_publication_catalogue import GluePublicationCatalogue
from dms_runtime.ownership import RuntimeScopeDenied
from dms_runtime.publication_component import PublicationTarget
from dms_runtime.publication_handler import PublicationHandler
from dms_runtime.publication_names import resolve_publication_table_name
from dms_runtime.publication_schema_reader import PublicationSchemaReader
from ingestion_registry.admission import IngestionRegistry
from ingestion_registry.progress import IngestionProgress


def build_handler(
    *,
    registry,
    base_lookup,
    operations,
    s3,
    glue,
    account_id,
    invoked_function_arn,
    settings,
):
    if not re.fullmatch(
        rf"arn:aws:lambda:[a-z0-9-]+:{re.escape(account_id)}:"
        r"function:[A-Za-z0-9_-]+:[1-9][0-9]*",
        invoked_function_arn or "",
    ):
        raise RuntimeScopeDenied(
            "Publication requires a numeric Lambda version in its account"
        )

    reconciliation_required = settings["reconciliation_required"]
    if type(reconciliation_required) is not bool:
        raise ValueError("reconciliation_required must be a boolean")

    lookup = DownstreamComponentLookup(
        base_lookup,
        component="publication",
        registry=registry,
    )
    progress = IngestionProgress(registry)
    downstream = BatchDownstream(
        resolve_deployment=lookup.resolve,
        read_stage=progress.read_stage,
    )

    def check_scope(request):
        ingestion_id = request["ingestion_id"]
        deployment = lookup.resolve(ingestion_id)
        if request["deployment"] != deployment:
            raise RuntimeScopeDenied(
                "Publication request differs from the pinned deployment"
            )

        context = read_downstream_context(
            registry=registry,
            lookup=lookup,
            ingestion_id=ingestion_id,
        )
        if (
            request["execution_context"] != context
            or request["contract"] != context["contract"]
            or context["table_identity"] != settings["table_identity"]
        ):
            raise RuntimeScopeDenied(
                "Publication request differs from the configured Registry context"
            )

        target = lookup.resolve_publication_receiver(ingestion_id, deployment)
        profile = settings["profile"]
        if (
            deployment["table"].get("publication_profile") != profile
            or target != {
                "profile": profile,
                "kind": "lambda",
                "arn": invoked_function_arn,
            }
        ):
            raise RuntimeScopeDenied(
                "Publication requires its pinned profile and Lambda version"
            )

        history = downstream.publication_prerequisites(
            ingestion_id,
            reconciliation_required=reconciliation_required,
        )["HISTORY_BASELINE"]
        if (
            history.get("kind") != "raw-history-commit"
            or history.get("commit_id") != request["history_commit_id"]
            or history.get("history_location") != request["history_location"]
            or any(
                history.get(field) != request["history_commit"][field]
                for field in ("bucket_name", "object_key", "version_id", "sha256")
            )
        ):
            raise RuntimeScopeDenied(
                "Publication requires the Registry's committed History evidence"
            )

    def resolve_target(request):
        context = request["execution_context"]
        table_name = resolve_publication_table_name(
            context["table_identity"], context["ingestion_version"]
        )
        history = settings["history"]
        contract = settings["contract"]
        database = settings["glue_database"]

        catalogue = GluePublicationCatalogue(
            client=glue,
            catalog_id=account_id,
            database=database,
            table=table_name,
            resolve_columns=PublicationSchemaReader(
                client=s3,
                history_bucket=history["bucket_name"],
                history_bucket_owner=history["bucket_owner"],
                history_prefix=history["prefix"],
                contract_bucket=contract["bucket_name"],
                contract_bucket_owner=contract["bucket_owner"],
                contract_prefix=contract["prefix"],
                max_archive_bytes=settings["max_archive_bytes"],
            ),
        )

        return PublicationTarget(
            client=s3,
            catalogue=catalogue,
            history_bucket=history["bucket_name"],
            history_bucket_owner=history["bucket_owner"],
            history_prefix=history["prefix"],
            database=database,
            table=table_name,
        )

    return PublicationHandler(
        table=operations,
        resolve_target=resolve_target,
        check_scope=check_scope,
    )


@lru_cache(maxsize=1)
def _get_handler(invoked_function_arn):
    from dms_runtime.lookup import PinnedRuntimeLookup
    from dms_runtime.ownership import RuntimeContext

    settings = json.loads(environ["PUBLICATION_SETTINGS"])
    account_id = settings["account_id"]
    region = environ["AWS_REGION"]
    session = boto3.session.Session(region_name=region)
    s3 = session.client("s3")
    registry = IngestionRegistry(
        session.client("dynamodb"),
        table_name=settings["registry_table_name"],
    )
    identity = settings["table_identity"]
    documents = settings["published_documents"]
    base_lookup = PinnedRuntimeLookup(
        registry,
        s3,
        context=RuntimeContext(
            environment=identity["environment"],
            account_id=account_id,
            region=region,
            source=identity["source"],
            database_name=identity["database_name"],
        ),
        allowed_bucket=documents["bucket_name"],
        allowed_prefix=documents["prefix"],
        expected_bucket_owner=documents["bucket_owner"],
    )

    return build_handler(
        registry=registry,
        base_lookup=base_lookup,
        operations=session.resource("dynamodb").Table(settings["operations_table_name"]),
        s3=s3,
        glue=session.client("glue"),
        account_id=account_id,
        invoked_function_arn=invoked_function_arn,
        settings=settings,
    )


def lambda_handler(event, context):
    return _get_handler(getattr(context, "invoked_function_arn", None)).handle(event)