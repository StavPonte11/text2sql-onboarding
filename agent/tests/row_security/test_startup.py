"""Start-up wiring: row security is turned on from settings, and a half-configured agent does not start."""

from types import SimpleNamespace

import pytest

from agent.row_security import disable, enable_from_settings
from agent.row_security.guard import is_enabled
from agent.row_security.mirage import MiragePolicyProvider

COMPLETE = dict(
    ROW_SECURITY_ENABLED=True,
    MIRAGE_URL="http://mirage.test",
    MIRAGE_API_KEY="00000000-0000-0000-0000-000000000000",
    MIRAGE_VERSION="7",
    MIRAGE_REALITY_ID="REAL0",
    MIRAGE_IS_REAL=True,
    MIRAGE_POLICY_ID="1",
    MIRAGE_CACHE_TTL_S=30.0,
    MCP_SERVICE_SECRET="s3cret",
    JEEN_METADATA_MCP_URL="http://jeen.test/api/mcp",
    JEEN_METADATA_MCP_KEY="key",
    JEEN_METADATA_CONNECTION_ID=89,
    ROW_SECURITY_JEEN_API_URL=None,
)


@pytest.fixture(autouse=True)
def _off():
    disable()
    yield
    disable()


def settings(**changes):
    return SimpleNamespace(**{**COMPLETE, **changes})


def test_off_by_default_changes_nothing():
    assert enable_from_settings(settings(ROW_SECURITY_ENABLED=False)) is False
    assert not is_enabled()


def test_complete_settings_turn_it_on():
    assert enable_from_settings(settings()) is True
    assert is_enabled()


def test_bindings_url_comes_from_the_mcp_url_unless_given():
    from agent.row_security import guard

    enable_from_settings(settings())
    provider = guard._active.provider
    assert isinstance(provider, MiragePolicyProvider)
    assert provider._bindings._url == (
        "http://jeen.test/api/governance/bindings?connection_id=89"
    )
    enable_from_settings(settings(ROW_SECURITY_JEEN_API_URL="http://other.test/"))
    assert guard._active.provider._bindings._url.startswith(
        "http://other.test/api/governance/bindings"
    )


@pytest.mark.parametrize(
    "missing",
    [
        "MIRAGE_URL",
        "MIRAGE_API_KEY",
        "MCP_SERVICE_SECRET",
        "JEEN_METADATA_MCP_KEY",
        "JEEN_METADATA_CONNECTION_ID",
    ],
)
def test_missing_setting_stops_the_start(missing):
    with pytest.raises(RuntimeError, match=missing):
        enable_from_settings(settings(**{missing: None}))
    assert not is_enabled()


def test_unknown_jeen_api_root_stops_the_start():
    with pytest.raises(RuntimeError, match="ROW_SECURITY_JEEN_API_URL"):
        enable_from_settings(settings(JEEN_METADATA_MCP_URL="http://jeen.test/mcp"))
    assert not is_enabled()
