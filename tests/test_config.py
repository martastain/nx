import pytest
from pydantic import ValidationError

from nx.config.config_model import ConfigModel


def test_postgres_overrides_rebuild_url() -> None:
    config = ConfigModel(
        postgres_url="postgresql://nx:nx@postgres:5432/nx",
        postgres_host="db.example",
        postgres_port=6543,
        postgres_name="other",
    )

    assert str(config.postgres_url) == "postgresql://nx:nx@db.example:6543/other"
    assert config.postgres_user == "nx"


def test_postgres_fields_populated_from_url() -> None:
    config = ConfigModel(postgres_url="postgresql://u:p@h:1234/d")

    assert config.postgres_host == "h"
    assert config.postgres_port == 1234
    assert config.postgres_name == "d"
    assert config.postgres_user == "u"
    assert config.postgres_password == "p"  # noqa: S105


def test_postgres_empty_host_override_is_rejected() -> None:
    with pytest.raises(ValidationError, match="Postgres host is not set"):
        ConfigModel(postgres_host="")


@pytest.mark.parametrize(
    "overrides",
    [
        {"postgres_pool_size": 0},
        {"postgres_max_inactive_connection_lifetime": -1},
        {"postgres_tcp_timeout": -1},
        {"postgres_tcp_timeout": 86401},
    ],
)
def test_invalid_pool_settings_are_rejected(overrides: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        ConfigModel(**overrides)
