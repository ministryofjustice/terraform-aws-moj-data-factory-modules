import re

import pytest

from dms_runtime.publication_names import resolve_publication_table_name


@pytest.fixture
def identity():
    return {
        "environment": "development",
        "source": "sandbox-postgres",
        "database_name": "dms_test",
        "schema_name": "public",
        "table_name": "dms_integration_test",
    }


def test_name_is_stable_across_retries_and_changes_with_version(identity):
    name = resolve_publication_table_name(identity, 3)

    assert name == resolve_publication_table_name(
        dict(reversed(list(identity.items()))), 3
    )
    assert name.endswith("_v3")
    assert resolve_publication_table_name(identity, 4) != name


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source", "sandbox_postgres"),
        ("database_name", "other_database"),
        ("schema_name", "other_schema"),
    ],
)
def test_name_disambiguates_source_table_identity(identity, field, value):
    name = resolve_publication_table_name(identity, 3)
    other = resolve_publication_table_name({**identity, field: value}, 3)

    assert other != name


def test_long_name_preserves_the_version_suffix(identity):
    name = resolve_publication_table_name(
        {**identity, "table_name": "long_table_name_" * 100}, 3
    )

    assert len(name) <= 255
    assert re.fullmatch(r"[a-z0-9_]+", name)
    assert name.endswith("_v3")


@pytest.mark.parametrize("version", [0, -1, True, "3"])
def test_rejects_invalid_ingestion_version(identity, version):
    with pytest.raises(ValueError, match="positive ingestion version"):
        resolve_publication_table_name(identity, version)