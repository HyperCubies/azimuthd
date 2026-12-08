"""Cold-start contracts shared by installed and checkout deployments."""
from contextlib import closing
import json
import sys

import pytest

from cortex.incidents import IncidentBridge
from cortex.runtime.daemon import load_config
from cortex.runtime.installed import package_version
from cortex.store import Store
from cortex_qq.business_migration import BusinessMigration


def test_installed_config_does_not_open_checkout(tmp_path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'state_dir': str(tmp_path), 'db_path': str(tmp_path / 'core.sqlite3')}))
    assert load_config(config)['_loaded_generation'] == {'package_version': package_version()}
    assert not (tmp_path / 'checkout.lock').exists()


def test_sdk_optional_even_when_reporting_is_configured(tmp_path, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, 'infra_incidents_sdk', None)
    monkeypatch.setattr('cortex.incidents.CENTER', tmp_path / 'absent')
    cfg = {'state_dir': str(tmp_path)}
    assert IncidentBridge.from_config(None, cfg) is None
    assert not caplog.records
    assert IncidentBridge.from_config(None, {**cfg, 'incident_database': 'optional.sqlite3'}) is None
    assert len(caplog.records) == 1 and 'optional incident SDK unavailable' in caplog.text


async def test_missing_new_qq_history_needs_no_legacy_source(tmp_path):
    with closing(Store(tmp_path / 'core.sqlite3')) as store:
        migration = BusinessMigration(store)
        path = tmp_path / 'new-group' / 'history.sqlite3'
        assert (await migration.source_on_host(path, '123'))['tables'] == {}
        assert not path.exists()
        with pytest.raises(FileNotFoundError):
            migration.source(path, '123')
