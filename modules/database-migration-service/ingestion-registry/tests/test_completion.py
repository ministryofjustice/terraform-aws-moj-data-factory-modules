from dataclasses import replace

import pytest

from ingestion_registry.completion import (
    CompletionConflict,
    IngestionCompletion,
)
from ingestion_registry.identity import TableIdentity
from ingestion_registry.lifecycle import (
    BASELINE_STAGES,
    IngestionLifecycle,
)
from ingestion_registry.ownership import (
    OwnershipLost,
    OwnershipUnavailable,
)
from ingestion_registry.progress import IngestionProgress, ProgressConflict
from ingestion_registry.references import S3ObjectReference
from ingestion_registry.requests import NewIngestionRequest
from ingestion_registry.task_groups import TaskGroupOwnership
from ingestion_registry.resource_bindings import BindingConflict


@pytest.fixture
def completion_setup(binding_setup):
    (
        registry,
        ownership,
        admitted,
        clock,
        claim,
        bindings,
        binding,
    ) = binding_setup

    binding["task_group"]["migration_type"] = "full-load"
    pinned = bindings.pin(claim, binding)

    progress = IngestionProgress(
        registry,
        clock=lambda: clock["now"],
    )

    for stage in BASELINE_STAGES:
        progress.record_stage(
            claim,
            stage=stage,
            status="SUCCEEDED",
            update_id=f"completed-{stage}",
            expected_revision=0,
            result_reference={
                "uri": f"s3://example-evidence/{stage}.json",
                "version_id": "evidence-version-one",
            },
        )

    lifecycle = IngestionLifecycle(
        progress,
        clock=lambda: clock["now"],
    )
    lifecycle.mark_baseline_ready(
        claim,
        reconciliation_required=False,
    )

    completion = IngestionCompletion(
        progress,
        clock=lambda: clock["now"],
    )

    evidence = S3ObjectReference(
        bucket_name="example-evidence",
        object_key="source/task-stopped.json",
        version_id="stopped-evidence-version-one",
        sha256="e" * 64,
    )

    return (
        registry,
        ownership,
        admitted,
        clock,
        claim,
        completion,
        evidence,
        pinned,
    )


def test_completion_releases_table_and_preserves_history(
    completion_setup,
):
    (
        registry,
        _,
        admitted,
        _,
        claim,
        completion,
        evidence,
        pinned,
    ) = completion_setup

    result = completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    ingestion = registry._read(
        f"INGESTION#{admitted.ingestion_id}",
        "META",
    )
    table = TableIdentity(**ingestion["table_identity"])
    head = registry._read(table.partition_key, "HEAD")

    assert result["ingestion_version"] == 1
    assert ingestion["status"] == "COMPLETED"
    assert "active_ingestion_id" not in head
    assert int(head["latest_version"]) == 1

    assert registry._read(
        pinned["boundary_key"],
        "RESERVATION",
    ) is not None

    assert registry._read(
        table.partition_key,
        "VERSION#00000000000000000001",
    )["ingestion_id"] == admitted.ingestion_id

    assert registry._read(
        f"INGESTION#{admitted.ingestion_id}",
        "STAGE#HISTORY_BASELINE",
    )["status"] == "SUCCEEDED"


def test_reingestion_allocates_next_version_after_completion(
    completion_setup,
):
    registry, _, admitted, _, claim, completion, evidence, _ = (
        completion_setup
    )

    completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    ingestion = registry._read(
        f"INGESTION#{admitted.ingestion_id}",
        "META",
    )

    next_ingestion = registry.admit(
        NewIngestionRequest(
            request_id="reingestion-two",
            operation="REINGESTION",
            table=TableIdentity(**ingestion["table_identity"]),
            configuration_revision=ingestion["configuration_revision"],
            artifact_revision=ingestion["artifact_revision"],
            extraction_generation="generation-two",
        )
    )

    assert next_ingestion.ingestion_version == 2
    assert next_ingestion.ingestion_id != admitted.ingestion_id


def test_completion_retry_returns_original_receipt(
    completion_setup,
):
    _, _, _, clock, claim, completion, evidence, _ = completion_setup

    first = completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    clock["now"] += 1000

    repeated = completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    assert repeated == first


def test_different_completion_evidence_is_rejected(
    completion_setup,
):
    _, _, _, _, claim, completion, evidence, _ = completion_setup

    completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    with pytest.raises(CompletionConflict, match="different"):
        completion.complete_full_load(
            claim,
            source_stopped_reference=replace(
                evidence,
                version_id="different-version",
            ),
        )


def test_expired_owner_cannot_complete(
    completion_setup,
):
    registry, _, admitted, clock, claim, completion, evidence, _ = (
        completion_setup
    )
    clock["now"] = claim.lease_expires_at

    with pytest.raises(OwnershipLost):
        completion.complete_full_load(
            claim,
            source_stopped_reference=evidence,
        )

    ingestion = registry._read(
        f"INGESTION#{admitted.ingestion_id}",
        "META",
    )
    table = TableIdentity(**ingestion["table_identity"])

    assert ingestion["status"] != "COMPLETED"
    assert registry._read(
        table.partition_key,
        "HEAD",
    )["active_ingestion_id"] == admitted.ingestion_id


def test_stale_execution_cannot_complete(
    completion_setup,
):
    _, ownership, admitted, clock, claim, completion, evidence, _ = (
        completion_setup
    )
    clock["now"] = claim.lease_expires_at

    ownership.claim(
        ingestion_id=admitted.ingestion_id,
        execution_id="replacement-execution",
    )

    with pytest.raises(OwnershipLost):
        completion.complete_full_load(
            claim,
            source_stopped_reference=evidence,
        )


def test_completed_ingestion_cannot_be_claimed_again(
    completion_setup,
):
    _, ownership, admitted, _, claim, completion, evidence, _ = (
        completion_setup
    )

    completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    with pytest.raises(OwnershipUnavailable):
        ownership.claim(
            ingestion_id=admitted.ingestion_id,
            execution_id="another-execution",
        )


def test_cdc_ingestion_cannot_use_full_load_completion(
    binding_setup,
):
    registry, _, _, clock, claim, bindings, binding = binding_setup
    bindings.pin(claim, binding)

    progress = IngestionProgress(
        registry,
        clock=lambda: clock["now"],
    )
    completion = IngestionCompletion(
        progress,
        clock=lambda: clock["now"],
    )

    evidence = S3ObjectReference(
        bucket_name="example-evidence",
        object_key="source/stopped.json",
        version_id="version-one",
        sha256="f" * 64,
    )

    with pytest.raises(CompletionConflict, match="CDC"):
        completion.complete_full_load(
            claim,
            source_stopped_reference=evidence,
        )


def test_completion_requires_a_ready_baseline(binding_setup):
    registry, _, _, clock, claim, bindings, binding = binding_setup
    binding["task_group"]["migration_type"] = "full-load"
    bindings.pin(claim, binding)

    completion = IngestionCompletion(
        IngestionProgress(
            registry,
            clock=lambda: clock["now"],
        ),
        clock=lambda: clock["now"],
    )

    evidence = S3ObjectReference(
        bucket_name="example-evidence",
        object_key="source/stopped.json",
        version_id="version-one",
        sha256="f" * 64,
    )

    with pytest.raises(CompletionConflict, match="ready baseline"):
        completion.complete_full_load(
            claim,
            source_stopped_reference=evidence,
        )


def test_completion_receipt_is_detached(completion_setup):
    _, _, _, _, claim, completion, evidence, _ = completion_setup

    first = completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )
    first["source_stopped_reference"]["version_id"] = "changed"

    repeated = completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    assert (
        repeated["source_stopped_reference"]["version_id"]
        == evidence.version_id
    )

def admit_next_ingestion(registry, ingestion_id):
    ingestion = registry._read(
        f"INGESTION#{ingestion_id}",
        "META",
    )

    return registry.admit(
        NewIngestionRequest(
            request_id="next-ingestion-boundary-test",
            operation="REINGESTION",
            table=TableIdentity(**ingestion["table_identity"]),
            configuration_revision=ingestion["configuration_revision"],
            artifact_revision=ingestion["artifact_revision"],
            extraction_generation=ingestion["extraction_generation"],
        )
    )


def test_old_completion_retry_preserves_new_ingestion_reservation(
    completion_setup,
):
    registry, _, admitted, _, claim, completion, evidence, _ = (
        completion_setup
    )

    original_receipt = completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    next_ingestion = admit_next_ingestion(
        registry,
        admitted.ingestion_id,
    )

    ingestion = registry._read(
        f"INGESTION#{admitted.ingestion_id}",
        "META",
    )
    table = TableIdentity(**ingestion["table_identity"])

    head_before = registry._read(table.partition_key, "HEAD")

    repeated_receipt = completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    head_after = registry._read(table.partition_key, "HEAD")

    assert repeated_receipt == original_receipt
    assert head_after == head_before
    assert head_after["active_ingestion_id"] == (
        next_ingestion.ingestion_id
    )
    assert int(head_after["latest_version"]) == 2


def test_reingestion_cannot_reuse_previous_landing_boundary(
    completion_setup,
):
    from ingestion_registry.resource_bindings import (
        BindingConflict,
        IngestionResourceBindings,
    )

    (
        registry,
        ownership,
        admitted,
        clock,
        claim,
        completion,
        evidence,
        pinned,
    ) = completion_setup

    completion.complete_full_load(
        claim,
        source_stopped_reference=evidence,
    )

    next_ingestion = admit_next_ingestion(
        registry,
        admitted.ingestion_id,
    )
    next_claim = ownership.claim(
        ingestion_id=next_ingestion.ingestion_id,
        execution_id="next-ingestion-execution",
    )

    bindings = IngestionResourceBindings(
        registry,
        clock=lambda: clock["now"],
    )

    with pytest.raises(BindingConflict):
        bindings.pin(
            next_claim,
            pinned["binding"],
        )

    reservation = registry._read(
        pinned["boundary_key"],
        "RESERVATION",
    )

    assert reservation["ingestion_id"] == admitted.ingestion_id

    # The failed transaction must not leave a partially pinned binding.
    assert registry._read(
        f"INGESTION#{next_ingestion.ingestion_id}",
        "BINDING",
    ) is None


def test_table_completion_preserves_shared_task_ownership(
    binding_setup,
):
    from ingestion_registry.task_groups import TaskGroupOwnership

    (
        registry,
        _,
        admitted,
        clock,
        claim,
        bindings,
        binding,
    ) = binding_setup

    binding["task_group"]["migration_type"] = "full-load"
    binding["task_group"]["tables"].append(
        {
            "schema_name": "public",
            "table_name": "another_selected_table",
        }
    )
    bindings.pin(claim, binding)

    groups = TaskGroupOwnership(
        registry,
        clock=lambda: clock["now"],
    )
    group_claim = groups.claim(
        ingestion_id=admitted.ingestion_id,
        execution_id="shared-task-execution",
    )

    group_before = registry._read(
        group_claim.group_key,
        "OWNERSHIP",
    )
    task_before = registry._read(
        group_claim.task_key,
        "OWNERSHIP",
    )

    progress = IngestionProgress(
        registry,
        clock=lambda: clock["now"],
    )

    for stage in BASELINE_STAGES:
        progress.record_stage(
            claim,
            stage=stage,
            status="SUCCEEDED",
            update_id=f"shared-task-completed-{stage}",
            expected_revision=0,
            result_reference={
                "uri": f"s3://example-evidence/{stage}.json",
                "version_id": "evidence-version-one",
            },
        )

    IngestionLifecycle(
        progress,
        clock=lambda: clock["now"],
    ).mark_baseline_ready(
        claim,
        reconciliation_required=False,
    )

    IngestionCompletion(
        progress,
        clock=lambda: clock["now"],
    ).complete_full_load(
        claim,
        source_stopped_reference=S3ObjectReference(
            bucket_name="example-evidence",
            object_key="source/shared-task-stopped.json",
            version_id="stopped-version-one",
            sha256="e" * 64,
        ),
    )

    assert registry._read(
        group_claim.group_key,
        "OWNERSHIP",
    ) == group_before

    assert registry._read(
        group_claim.task_key,
        "OWNERSHIP",
    ) == task_before


def test_lost_completion_response_is_recovered_by_retry(
    completion_setup,
    monkeypatch,
):
    from botocore.exceptions import ReadTimeoutError

    registry, _, admitted, _, claim, completion, evidence, _ = (
        completion_setup
    )

    original_write = registry.client.transact_write_items

    def commit_then_lose_response(**kwargs):
        original_write(**kwargs)
        raise ReadTimeoutError(
            endpoint_url="https://dynamodb.eu-west-2.amazonaws.com",
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            registry.client,
            "transact_write_items",
            commit_then_lose_response,
        )

        with pytest.raises(ReadTimeoutError):
            completion.complete_full_load(
                claim,
                source_stopped_reference=evidence,
            )

    stored_receipt = registry._read(
        f"INGESTION#{admitted.ingestion_id}",
        "COMPLETION",
    )
    assert stored_receipt is not None

    # A retry must read the committed receipt without writing again.
    def unexpected_write(**kwargs):
        pytest.fail(
            "A committed completion retry must not write again"
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            registry.client,
            "transact_write_items",
            unexpected_write,
        )

        recovered_receipt = completion.complete_full_load(
            claim,
            source_stopped_reference=evidence,
        )

    assert recovered_receipt == stored_receipt
    assert registry._read(
        f"INGESTION#{admitted.ingestion_id}",
        "META",
    )["status"] == "COMPLETED"

def record_processing_for_abandonment(progress, claim):
    return progress.record_stage(
        claim,
        stage="PROCESSING",
        status="RUNNING",
        update_id="processing-reserved",
        expected_revision=0,
        result_reference={
            "kind": "processing-operation",
            "operation_id": "a" * 64,
            "request_fingerprint": "b" * 64,
        },
    )


def record_failed_processing_for_abandonment(progress, claim, running):
    return progress.record_stage(
        claim,
        stage="PROCESSING",
        status="FAILED",
        update_id="processing-failed",
        expected_revision=int(running["revision"]),
        result_reference=running["result_reference"],
        error_summary="Worker rejected the pinned input",
    )


def test_abandon_failed_processing_releases_head_and_preserves_evidence(
    binding_setup,
):
    registry, ownership, admitted, clock, claim, bindings, binding = binding_setup
    bindings.pin(claim, binding)
    progress = IngestionProgress(registry, clock=lambda: clock["now"])
    completion = IngestionCompletion(progress, clock=lambda: clock["now"])
    partition_key = f"INGESTION#{admitted.ingestion_id}"

    progress.record_stage(
        claim,
        stage="HISTORY_BASELINE",
        status="SUCCEEDED",
        update_id="history-baseline-succeeded",
        expected_revision=0,
        result_reference={"kind": "raw-history-commit", "commit_id": "commit-one"},
    )
    history_before = registry._read(partition_key, "STAGE#HISTORY_BASELINE")

    running = record_processing_for_abandonment(progress, claim)
    failed = record_failed_processing_for_abandonment(progress, claim, running)

    receipt = completion.abandon_failed_processing(claim)

    ingestion = registry._read(partition_key, "META")
    table = TableIdentity(**ingestion["table_identity"])
    head = registry._read(table.partition_key, "HEAD")

    assert ingestion["status"] == "ABANDONED"
    assert "active_ingestion_id" not in head
    assert int(head["latest_version"]) == int(ingestion["ingestion_version"])
    assert receipt["stage_revision"] == int(failed["revision"])
    assert receipt["result_reference"] == running["result_reference"]
    assert receipt["error_summary"] == failed["error_summary"]
    assert completion.abandon_failed_processing(claim) == receipt
    assert registry._read(partition_key, "STAGE#PROCESSING") == failed
    assert registry._read(partition_key, "STAGE#HISTORY_BASELINE") == history_before
    assert registry._read(partition_key, "COMPLETION") is None

    with pytest.raises(OwnershipUnavailable):
        ownership.claim(
            ingestion_id=admitted.ingestion_id,
            execution_id="another-execution",
        )

    next_ingestion = registry.admit(
        NewIngestionRequest(
            request_id="reingestion-after-abandonment",
            operation="REINGESTION",
            table=table,
            configuration_revision=ingestion["configuration_revision"],
            artifact_revision=ingestion["artifact_revision"],
            extraction_generation="generation-two",
        )
    )
    next_head = registry._read(table.partition_key, "HEAD")
    assert next_head["active_ingestion_id"] == next_ingestion.ingestion_id
    assert int(next_head["latest_version"]) == int(head["latest_version"]) + 1

    assert completion.abandon_failed_processing(claim) == receipt
    assert registry._read(table.partition_key, "HEAD") == next_head


@pytest.mark.parametrize("failed_stage", [False, True], ids=["running", "stale-claim"])
def test_abandonment_rejection_preserves_head(binding_setup, failed_stage):
    registry, _, admitted, clock, claim, bindings, binding = binding_setup
    bindings.pin(claim, binding)
    progress = IngestionProgress(registry, clock=lambda: clock["now"])
    completion = IngestionCompletion(progress, clock=lambda: clock["now"])
    partition_key = f"INGESTION#{admitted.ingestion_id}"

    running = record_processing_for_abandonment(progress, claim)
    if failed_stage:
        record_failed_processing_for_abandonment(progress, claim, running)
        attempted_claim = replace(claim, fencing_token=claim.fencing_token + 1)
        expected_error = OwnershipLost
    else:
        attempted_claim = claim
        expected_error = CompletionConflict

    metadata_before = registry._read(partition_key, "META")
    table = TableIdentity(**metadata_before["table_identity"])
    head_before = registry._read(table.partition_key, "HEAD")

    with pytest.raises(expected_error):
        completion.abandon_failed_processing(attempted_claim)

    assert registry._read(partition_key, "ABANDONMENT") is None
    assert registry._read(partition_key, "META") == metadata_before
    assert registry._read(table.partition_key, "HEAD") == head_before

def test_cancel_before_task_claim_releases_head_and_is_idempotent(binding_setup):
    registry, ownership, admitted, clock, claim, bindings, binding = binding_setup
    pinned = bindings.pin(claim, binding)
    progress = IngestionProgress(registry, clock=lambda: clock["now"])
    completion = IngestionCompletion(progress, clock=lambda: clock["now"])
    partition_key = f"INGESTION#{admitted.ingestion_id}"

    before = registry._read(partition_key, "META")
    table = TableIdentity(**before["table_identity"])

    receipt = completion.cancel_before_task_claim(claim)

    assert registry._read(partition_key, "META")["status"] == "CANCELLED"
    head = registry._read(table.partition_key, "HEAD")
    assert "active_ingestion_id" not in head
    assert int(head["latest_version"]) == int(before["ingestion_version"])
    assert receipt["binding_fingerprint"] == pinned["binding_fingerprint"]
    assert registry._read(partition_key, "CANCELLATION") == receipt
    assert completion.cancel_before_task_claim(claim) == receipt

    with pytest.raises(OwnershipUnavailable):
        ownership.claim(
            ingestion_id=admitted.ingestion_id,
            execution_id="another-execution",
        )

@pytest.mark.parametrize("blocker", ["task-owner", "stale-claim"])
def test_cancel_before_task_claim_rejects_unsafe_cancellation(
    binding_setup, blocker
):
    registry, _, admitted, clock, claim, bindings, binding = binding_setup
    bindings.pin(claim, binding)
    progress = IngestionProgress(registry, clock=lambda: clock["now"])
    completion = IngestionCompletion(progress, clock=lambda: clock["now"])
    partition_key = f"INGESTION#{admitted.ingestion_id}"

    if blocker == "task-owner":
        TaskGroupOwnership(registry, clock=lambda: clock["now"]).claim(
            ingestion_id=admitted.ingestion_id,
            execution_id=claim.execution_id,
            lease_seconds=900,
        )
        attempted_claim = claim
        expected_error = ProgressConflict
    else:
        attempted_claim = replace(claim, fencing_token=claim.fencing_token + 1)
        expected_error = OwnershipLost

    metadata_before = registry._read(partition_key, "META")
    table = TableIdentity(**metadata_before["table_identity"])
    head_before = registry._read(table.partition_key, "HEAD")
    assert head_before["active_ingestion_id"] == admitted.ingestion_id

    with pytest.raises(expected_error):
        completion.cancel_before_task_claim(attempted_claim)

    assert registry._read(partition_key, "CANCELLATION") is None
    assert registry._read(partition_key, "META") == metadata_before
    assert registry._read(table.partition_key, "HEAD") == head_before

@pytest.mark.parametrize("has_receipt", [True, False], ids=["transfer", "no-receipt"])
def test_pin_reuses_landing_only_after_verified_cancellation(
    binding_setup, has_receipt
):
    registry, ownership, admitted, clock, claim, bindings, binding = binding_setup
    pinned = bindings.pin(claim, binding)
    old_pk = f"INGESTION#{admitted.ingestion_id}"
    old_meta = registry._read(old_pk, "META")
    table = TableIdentity(**old_meta["table_identity"])
    boundary_key = pinned["boundary_key"]
    original_reservation = registry._read(boundary_key, "RESERVATION")

    progress = IngestionProgress(registry, clock=lambda: clock["now"])
    completion = IngestionCompletion(progress, clock=lambda: clock["now"])
    receipt = completion.cancel_before_task_claim(claim)

    if not has_receipt:
        registry.client.delete_item(
            TableName=registry.table_name,
            Key=registry._encode({"pk": old_pk, "sk": "CANCELLATION"}),
        )

    next_ingestion = registry.admit(
        NewIngestionRequest(
            request_id="reuse-cancelled-landing",
            operation="REINGESTION",
            table=table,
            configuration_revision=old_meta["configuration_revision"],
            artifact_revision=old_meta["artifact_revision"],
            extraction_generation=old_meta["extraction_generation"],
        )
    )
    next_claim = ownership.claim(
        ingestion_id=next_ingestion.ingestion_id,
        execution_id="reuse-cancelled-landing-execution",
    )
    next_pk = f"INGESTION#{next_ingestion.ingestion_id}"

    if not has_receipt:
        with pytest.raises(BindingConflict, match="verified pre-start cancellation"):
            bindings.pin(next_claim, binding)

        assert registry._read(next_pk, "BINDING") is None
        assert registry._read(boundary_key, "RESERVATION") == original_reservation
        return

    new_binding = bindings.pin(next_claim, binding)

    assert new_binding["boundary_key"] == boundary_key
    assert registry._read(boundary_key, "RESERVATION")["ingestion_id"] == (
        next_ingestion.ingestion_id
    )
    assert bindings.pin(next_claim, binding) == new_binding
    assert registry._read(old_pk, "BINDING") == pinned
    assert registry._read(old_pk, "CANCELLATION") == receipt