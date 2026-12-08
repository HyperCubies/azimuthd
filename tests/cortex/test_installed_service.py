"""Cold-start contracts shared by installed and checkout deployments."""
from contextlib import closing
import json

import pytest

from cortex.extensions import ExtensionError, require_component
from cortex.runtime.daemon import load_config
from cortex.runtime.installed import package_version
from cortex.store import Store
from cortex_qq.business_migration import BusinessMigration


def test_installed_config_does_not_open_checkout(tmp_path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'state_dir': str(tmp_path), 'db_path': str(tmp_path / 'core.sqlite3')}))
    assert load_config(config)['_loaded_generation'] == {'package_version': package_version()}
    assert not (tmp_path / 'checkout.lock').exists()


def test_incident_reporting_requires_explicit_binding():
    assert require_component({}, 'core.incidents', required=False) is None
    with pytest.raises(ExtensionError, match='core.incidents: explicit extension binding required'):
        require_component({}, 'core.incidents', required=True)


async def test_public_core_health_without_incident_extension(tmp_path):
    import httpx

    from cortex.api import create_app
    from cortex.egress import Delivery

    with closing(Store(tmp_path / 'core.sqlite3')) as store:
        app = create_app(store, Delivery(store, {}), run_delivery=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://core') as client:
            health = (await client.get('/health')).json()
        assert health['ok'] is True
        assert health['incident_bridge']['configured'] is False


async def test_missing_new_qq_history_needs_no_legacy_source(tmp_path):
    with closing(Store(tmp_path / 'core.sqlite3')) as store:
        migration = BusinessMigration(store)
        path = tmp_path / 'new-group' / 'history.sqlite3'
        assert (await migration.source_on_host(path, '123'))['tables'] == {}
        assert not path.exists()
        with pytest.raises(FileNotFoundError):
            migration.source(path, '123')
