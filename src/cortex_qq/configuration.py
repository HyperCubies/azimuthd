"""Self-contained route configuration and one-time legacy conversion.

Only upgrade_payload reads old config files. Native hosts consume the resulting
route document, hot-reloaded by RouteTable, and never mount a Controller.
"""
from copy import deepcopy
from pathlib import Path
import json
import math
import sys

_RETIRED_PREFERENCE_KEYS = (
    'feed_enabled',
    'root',
    'feed_root',
    'codex_home',
    'default_group_enabled',
    'group_overrides',
    'shared_registry',
    'glance_group_id',
    'live_since',
    'poll_seconds',
    'model',
    'effort',
)


def _normalize_preference_learning(raw_pref):
    if not isinstance(raw_pref, dict):
        return raw_pref
    cleaned = {k: v for k, v in raw_pref.items() if k not in _RETIRED_PREFERENCE_KEYS}
    shared = raw_pref.get('shared_registry')
    if isinstance(shared, dict):
        if not cleaned.get('qq_owner_user_id') and str(raw_pref.get('owner_user_id', '')).isdigit():
            cleaned['qq_owner_user_id'] = str(raw_pref['owner_user_id'])
        cleaned['registry_file'] = shared['path']
        cleaned['namespace'] = shared['team_id']
        cleaned['owner_user_id'] = shared['owner_user_id']
    return cleaned


def upgrade_payload(document):
    updated=deepcopy(document)
    for gid,route in updated.get('qq',{}).get('groups',{}).items():
        route['group_id']=str(gid)
        if route.get('configuration'):
            if route['configuration'].get('preference_learning'):
                route['configuration']['preference_learning'] = _normalize_preference_learning(
                    route['configuration']['preference_learning']
                )
            continue
        path=route.get('legacy_config_path')
        if not path:
            raise ValueError('QQ route has no configuration source: '+gid)
        raw=json.loads(Path(path).read_text())
        binding=deepcopy(raw['bindings'][gid])
        binding.update(workspace=route['workspace'],agent=route.get('agent',binding.get('agent','codex')))
        if route['scope']=='public':binding['codex_thread_mode']='per_request'
        if route.get('codex_home'):binding['codex_home']=route['codex_home']
        raw['bindings']={gid:binding}
        if raw.get('preference_learning'):
            raw['preference_learning'] = _normalize_preference_learning(raw['preference_learning'])
        route['archive_source']=str(Path(raw['db_path']).resolve())
        route['configuration']=raw
        route['configuration_source']=str(Path(path).resolve())
        route.pop('legacy_config_path',None)
    updated['schema_version']=2
    return updated


def route_turn_timeout(route):
    value = route['turn_timeout_seconds']
    if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
        raise ValueError('QQ route turn_timeout_seconds must be null or a positive finite number')
    return value


def parse_route(route,root):
    from cortex_qq.configs import ControllerConfig
    if 'turn_timeout_seconds' in route:
        route_turn_timeout(route)
    raw=deepcopy(route['configuration']);gid=str(route['group_id'])
    legacy_key = root.get('qq_legacy_behavior_key')
    if legacy_key and legacy_key != 'group_behavior' and legacy_key in raw:
        previous = raw.pop(legacy_key)
        if 'group_behavior' in raw and raw['group_behavior'] != previous:
            raise ValueError('conflicting group behavior declarations')
        raw['group_behavior'] = previous
    if raw.get('preference_learning'):
        raw['preference_learning'] = _normalize_preference_learning(raw['preference_learning'])
    raw['bindings']={gid:{**raw['bindings'][gid],'group_id':gid,'workspace':route['workspace'],
                         'agent':route.get('agent',raw['bindings'][gid].get('agent','codex'))}}
    selected = raw['bindings'][gid]
    access = str(selected.setdefault('access', route['scope'])).strip().lower()
    if route['scope'] == 'public' and access == 'semi_public':
        # A semi-public audience on a public host inherits the full public fence.
        selected['access'] = access = 'public'
    if (access == 'public') != (route['scope'] == 'public'):
        raise ValueError('QQ binding access does not match route scope')
    if route['scope'] == 'public':
        selected['codex_thread_mode'] = 'per_request'
    if route.get('codex_home'):raw['bindings'][gid]['codex_home']=route['codex_home']
    port=18186 if route['scope']=='public' else 18185
    raw['internal_base_url']=root.get('qq_'+route['scope']+'_url',f'http://127.0.0.1:{port}')
    raw['internal_port']=port;raw['internal_host']='127.0.0.1';raw['controller_python']=sys.executable
    # Native hosts run this Cortex generation, not a historical per-group source.
    raw['controller_runtime_prefix']=sys.prefix
    raw['controller_source_root']=str(Path(__file__).resolve().parents[1])
    raw['cortex_db']=root['db_path'];raw['cortex_media_dir']=str(Path(root['state_dir'])/'inbound-media')
    raw['cortex_artifact_dir']=str(Path(root['state_dir'])/'artifacts')
    raw['cortex_renderer_url']=root.get('renderer_url')
    # Exact existing gateway identities are carried by routes, not recomputed
    # from the legacy DB path or a defensive digest.
    if route.get('reliable_consumer_id'):raw.setdefault('reliable_consumer_ids',{})[gid]=route['reliable_consumer_id']
    if route.get('reliable_consumer_channel'):raw.setdefault('reliable_consumer_channels',{})[gid]=route['reliable_consumer_channel']
    return ControllerConfig.model_validate(raw,context={'native_harness_fallback':True})


def registry_config_for(config):
    spec = config.preference_learning
    return {
        'team_id': spec.namespace,
        'owner_user_id': spec.owner_user_id,
        **({'qq_owner_user_id': spec.qq_owner_user_id} if spec.qq_owner_user_id else {}),
        'profile_preferences_file': str(spec.registry_file),
        'registry_url': spec.registry_url,
        'credential_source': str(spec.credential_source) if spec.credential_source else None,
        'registry_http_timeout': spec.registry_http_timeout,
    }


def session_route(route,config):
    gid=str(route['group_id']);binding=config.bindings[gid]
    env={}
    home=route.get('codex_home') or binding.codex_home or env.get('CODEX_HOME')
    if home:env['CODEX_HOME']=str(home)
    data={**route,'group_id':gid,'legacy_db_path':route.get('archive_source') or str(config.db_path),
          'commentary_projection':binding.commentary_projection,
          'qq_thread_mode':route.get('qq_thread_mode') or binding.qq_thread_mode,
          'coordinator_slack_channel':(
              str(route['coordinator_slack_channel']).strip() or None
              if 'coordinator_slack_channel' in route and route.get('coordinator_slack_channel') is not None
              else (str(binding.coordinator_slack_channel).strip() or None if binding.coordinator_slack_channel else None)
          ),
          'engineering_methodology':route.get('engineering_methodology') or binding.engineering_methodology,
          'progress_box_interval_seconds':(
              route['progress_box_interval_seconds']
              if route.get('progress_box_interval_seconds') is not None
              else binding.progress_box_interval_seconds
          ),
          'progress_box_render_image':(
              bool(route['progress_box_render_image'])
              if route.get('progress_box_render_image') is not None
              else binding.progress_box_render_image
          ),
          'environment':env,'codex':config.codex.model_dump(mode='json'),
          'agy':config.agy.model_dump(mode='json') if config.agy else {},
          'preference_learning':config.preference_learning.model_dump(mode='json') if config.preference_learning else None}
    if home:data['codex']['home']=str(home)
    if config.preference_learning and config.preference_learning.enabled:
        data.update(registry_config_for(config))
    return data
