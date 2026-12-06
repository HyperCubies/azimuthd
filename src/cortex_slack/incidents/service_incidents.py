"""Bounded probes for explicitly registered local infrastructure services."""
from cortex import paths
from contextlib import closing
import asyncio
import configparser
import hashlib
import io
import ipaddress
import json
import math
from pathlib import Path
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

REFERENCE = r'[A-Z0-9]+:[CG][A-Z0-9]+:\d+\.\d+'
KINDS = {'markdown', 'http-json', 'heartbeat-json', 'reported'}
ERRORS = {'connection_refused', 'network_unavailable', 'http_error', 'renderer_unavailable',
          'render_probe_failed', 'invalid_service_response', 'worker_not_ready', 'check_failed',
          'heartbeat_stale', 'health_unavailable', 'operation_failed', 'output_degraded'}
ERRORS |= {'probe_timeout', 'render_probe_timeout', 'render_http_error', 'invalid_render_artifact'}
DIAGNOSTIC_STAGES = {'https', 'udp', 'remote', 'core', 'accounting', 'client_start', 'client_cleanup',
                     'socks_connect', 'socks_greeting', 'socks_udp_associate',
                     'udp_dns_send', 'udp_dns_receive', 'udp_dns_validate'}
DIAGNOSTIC_EXCEPTIONS = {'TimeoutError', 'RuntimeError', 'OSError', 'EOFError', 'ProbeError',
                         'ConnectionRefusedError', 'ConnectionResetError', 'TimeoutExpired',
                         'JSONDecodeError', 'FileNotFoundError', 'PermissionError', 'ValueError'}


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def local_url(value):
    if not isinstance(value, str):
        raise ValueError('service endpoints must be explicit local HTTP URLs')
    p = urllib.parse.urlsplit(value)
    try:
        valid = (p.scheme == 'http' and ipaddress.ip_address(p.hostname).is_loopback
                 and p.port and not p.username and not p.password and not p.query and not p.fragment
                 and '..' not in p.path.split('/'))
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ValueError('service endpoints must be explicit local HTTP URLs')


def pointer(value, path):
    """RFC 6901 JSON pointers; absence fails a check, it never means healthy."""
    for token in path.split('/')[1:]:
        token = token.replace('~1', '/').replace('~0', '~')
        if isinstance(value, list) and not re.fullmatch(r'0|[1-9][0-9]*', token):
            raise KeyError('invalid array index')
        value = value[int(token)] if isinstance(value, list) else value[token]
    return value


def validate_check(check, kind):
    if not isinstance(check, dict) or not isinstance(check.get('expect'), dict) or not check['expect']:
        raise ValueError('functional checks require explicit JSON expectations')
    for path, expected in check['expect'].items():
        if not isinstance(path, str) or not path.startswith('/') or re.search(r'~(?![01])', path):
            raise ValueError('invalid JSON pointer')
        values = expected if isinstance(expected, list) else [expected]
        if not values or any(type(v) not in (str, int, float, bool, type(None)) or
                             (type(v) is float and not math.isfinite(v)) for v in values):
            raise ValueError('expectations must be JSON scalar values or alternatives')
    if kind == 'http-json':
        local_url(check.get('url'))
    else:
        if not isinstance(check.get('path'), str) or not Path(check['path']).is_absolute():
            raise ValueError('heartbeat checks require an explicit absolute file')
        if not positive(check.get('stale_after_seconds')) or not isinstance(check.get('heartbeat_pointer'), str):
            raise ValueError('heartbeat age and timestamp pointer required')
        if not check['heartbeat_pointer'].startswith('/'):
            raise ValueError('invalid heartbeat pointer')
    for field in ('diagnostics_pointer', 'evidence_time_pointer'):
        if field in check:
            path = check[field]
            if not isinstance(path, str) or not path.startswith('/') or re.search(r'~(?![01])', path):
                raise ValueError('invalid ' + field)


def reference(value):
    if not isinstance(value, str) or not re.fullmatch(REFERENCE, value):
        raise ValueError('invalid service incident source')
    return value


def validate(service):
    if (not isinstance(service, dict) or not re.fullmatch(r'[a-z][a-z0-9-]{0,60}', service.get('name', ''))
            or service.get('kind') not in KINDS
            or (service.get('kind') != 'reported' and not positive(service.get('interval_seconds')))):
        raise ValueError('invalid monitored service')
    reference(service.get('source'))
    if 'incident_group' in service and (not isinstance(service['incident_group'], str) or
            not re.fullmatch(r'[a-z][a-z0-9_.:-]{0,119}', service['incident_group'])):
        raise ValueError('invalid incident fault group')
    if 'functional_interval_seconds' in service and not positive(service['functional_interval_seconds']):
        raise ValueError('invalid functional check interval')
    if 'functional_timeout_seconds' in service and not positive(service['functional_timeout_seconds']):
        raise ValueError('invalid functional request timeout')
    if service.get('verification_scope', 'intake-only' if service['kind']=='reported' else 'functional') not in ('functional', 'availability', 'intake-only'):
        raise ValueError('invalid verification coverage')
    if service['kind'] == 'markdown':
        for field in ('url', 'backend'):
            local_url(service.get(field))
    if 'local_paragraphs' in service and (service['kind'] != 'markdown'
                                        or type(service['local_paragraphs']) is not bool):
        raise ValueError('local_paragraphs requires a markdown service and boolean')
    if service['kind'] not in ('markdown', 'reported'):
        for group in ('health', 'functional'):
            if group == 'functional' and service.get('verification_scope') == 'availability' and not service.get(group):
                continue
            if not isinstance(service.get(group), list) or not service[group]:
                raise ValueError('registered service needs health and functional checks')
            for check in service[group]:
                validate_check(check, service['kind'])
    if service['kind'] == 'reported' and 'recovery' in service:
        if (service.get('verification_scope') != 'functional' or
                not isinstance(service['recovery'], list) or not service['recovery']):
            raise ValueError('reported recovery needs explicit functional file checks')
        for check in service['recovery']:
            validate_check(check, 'heartbeat-json')
    if not isinstance(service.get('error_codes', []), list):
        raise ValueError('error_codes must be a list')
    for code in service.get('error_codes', []):
        if not isinstance(code, str) or not re.fullmatch(r'[a-z][a-z0-9_.-]{0,79}', code):
            raise ValueError('invalid registered error code')
    if (not isinstance(service.get('inventory_ids', []), list) or
            any(not isinstance(v, str) or not re.fullmatch(r'(publication|supervisor):[A-Za-z0-9_.-]+', v)
                for v in service.get('inventory_ids', []))):
        raise ValueError('invalid inventory identity')
    return service


def coverage(policy, registry_dir=None, supervisor_dir='/etc/supervisor/conf.d'):
    """Read inventory identities, never credentials, commands or environment values."""
    if registry_dir is None:
        registry_dir = paths.setting('CORTEX_SERVICE_INGRESS_REGISTRY',
                                     paths.resolve_state_dir() / 'service-ingress/registry')
    registrations = policy.get('services', {}) if policy else {}
    identities = {}
    for name, entry in registrations.items():
        for ident in [f'publication:{name}', f'supervisor:{name}', *entry.get('inventory_ids', [])]:
            identities[ident] = name
    publications = []; programs = []; errors = []
    for path in sorted(Path(registry_dir).glob('*.json')):
        try:
            value = json.loads(path.read_text())
            if value.get('enabled') is not True: continue
            name = value['name']
            publications.append({'name': name, 'registration': identities.get('publication:'+name)})
        except (OSError, ValueError, KeyError, TypeError):
            errors.append({'file': path.name, 'error': 'unreadable_publication'})
    for path in sorted(Path(supervisor_dir).glob('*.conf')):
        try:
            parser = configparser.ConfigParser(interpolation=None, strict=False); parser.read(path)
            for section in parser.sections():
                if not section.startswith('program:'): continue
                name = section.split(':', 1)[1]
                programs.append({'name': name, 'autostart': parser.getboolean(section, 'autostart', fallback=True),
                                 'registration': identities.get('supervisor:'+name)})
        except (OSError, configparser.Error, ValueError):
            errors.append({'file': path.name, 'error': 'unreadable_program_inventory'})
    def distribution(items):
        return {'total': len(items), 'registered': sum(bool(x['registration']) for x in items),
                'unregistered': sum(not x['registration'] for x in items)}
    return {'ok': not errors, 'registrations': [
                {'name': name, 'kind': entry['kind'], 'verification_scope': entry.get('verification_scope', 'intake-only' if entry['kind']=='reported' else 'functional')}
                for name, entry in sorted(registrations.items())],
            'publications': publications, 'publication_counts': distribution(publications),
            'local_paragraph_checks': sorted(name for name, entry in registrations.items()
                                             if entry.get('local_paragraphs') is True),
            'supervisor_programs': programs, 'program_counts': distribution(programs), 'errors': errors,
            'boundary': 'Inventory entries, not unique processes. Registration and readiness are not end-to-end functional coverage.'}


def check_diagnostics(value, check, error_codes):
    """Explicit opt-in; only typed stage evidence, never arbitrary response text."""
    if 'diagnostics_pointer' not in check:
        return {}
    try:
        document = pointer(value, check['diagnostics_pointer'])
    except (KeyError, IndexError, TypeError, ValueError):
        return {}
    if not isinstance(document, dict):
        return {}

    def retain(item):
        if not isinstance(item, dict):
            return {}
        safe = {}
        for key, allowed in [('stage', DIAGNOSTIC_STAGES), ('error', set(error_codes)),
                             ('status', {'ok', 'failed', 'not_checked'}),
                             ('exception_type', DIAGNOSTIC_EXCEPTIONS)]:
            if isinstance(item.get(key), str) and item[key] in allowed:
                safe[key] = item[key]
        for key in ('attempts', 'elapsed_seconds'):
            if type(item.get(key)) in (int, float) and math.isfinite(item[key]) and item[key] >= 0:
                safe[key] = item[key]
        return safe

    safe = retain(document)
    if isinstance(document.get('checks'), list):
        safe['checks'] = [retained for item in document['checks'] if (retained := retain(item))]
    return {'diagnostics': safe} if safe else {}


def json_check(check, kind, timeout=3, *, error_codes=()):
    """Check registered predicates and retain evidence actually used by recovery."""
    try:
        if kind == 'http-json':
            raw = request(check['url'], timeout=timeout)
        else:
            with Path(check['path']).open('rb') as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                raise ValueError('health document exceeds memory budget')
        value = json.loads(raw)
        evidence = check_diagnostics(value, check, error_codes)
        failures = []
        for path, expected in check['expect'].items():
            actual = pointer(value, path)
            # bool and int compare equal in Python but are different JSON states.
            choices = expected if isinstance(expected, list) else [expected]
            if not any(type(actual) is type(want) and actual == want for want in choices):
                item = {'pointer': path, 'actual_type': type(actual).__name__, 'expected': expected}
                # Retain the selected predicate value, not the entire response.
                if actual is None or type(actual) in (int, float, bool):
                    item['actual'] = actual
                failures.append(item)
        if failures:
            return {'ok': False, 'error': 'check_failed', 'failed_predicates': failures, **evidence}
        if kind == 'heartbeat-json':
            stamp = pointer(value, check['heartbeat_pointer'])
            if (type(stamp) not in (float, int) or not math.isfinite(stamp) or
                    not 0 <= time.time() - stamp <= check['stale_after_seconds']):
                return {'ok': False, 'error': 'heartbeat_stale'}
        result = {'ok': True, 'predicates': len(check['expect']), **evidence}
        if kind == 'heartbeat-json':result['heartbeat_at'] = stamp
        if 'evidence_time_pointer' in check:
            proved_at = pointer(value, check['evidence_time_pointer'])
            if (type(proved_at) not in (int, float) or not math.isfinite(proved_at)
                    or not 0 <= proved_at <= time.time()):
                raise ValueError('invalid evidence timestamp')
            result['evidence_at'] = proved_at
        return result
    except urllib.error.HTTPError as exc:
        status = exc.code; exc.close()
        return {'ok': False, 'error': 'http_error', 'http_status': status}
    except (TimeoutError, urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, 'reason', exc)
        if isinstance(reason, TimeoutError):
            return {'ok': False, 'error': 'probe_timeout', 'exception_type': 'TimeoutError', 'timeout_seconds': timeout}
        return {'ok': False, 'error': 'connection_refused' if isinstance(reason, ConnectionRefusedError)
                else 'health_unavailable', 'exception_type':type(reason).__name__, 'message':str(reason)}
    except (ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
        return {'ok': False, 'error': 'invalid_service_response',
                'exception_type':type(exc).__name__, 'message':str(exc)}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, data=None, content_type=None, limit=65536, timeout=3):
    headers = {'Content-Type': content_type} if content_type else {}
    req = urllib.request.Request(url, data=data, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with closing(opener.open(req, timeout=timeout)) as response:
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError('service probe response exceeds budget')
        return body


def endpoint(url):
    """Return classified failures, never exception messages or arbitrary response text."""
    try:
        health = json.loads(request(url.rstrip('/') + '/health'))
        catalog = json.loads(request(url.rstrip('/') + '/v1/renderers'))
        if health.get('status') != 'ready' or health.get('worker_ready') is not True:
            return {'ok': False, 'error': 'worker_not_ready'}
        if not any(r.get('name') == 'markdown' and r.get('version') == 1 for r in catalog.get('renderers', [])):
            return {'ok': False, 'error': 'renderer_unavailable'}
        return {'ok': True, 'renderer': 'markdown/v1'}
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        return {'ok': False, 'error': 'http_error', 'http_status': status}
    except (TimeoutError, urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, 'reason', exc)
        return {'ok': False, 'error': 'connection_refused' if isinstance(reason, ConnectionRefusedError)
                else 'network_unavailable'}
    except (ValueError, TypeError, AttributeError):
        return {'ok': False, 'error': 'invalid_service_response'}


def formula_render(url, timeout=25):
    boundary = 'incident-probe-' + uuid.uuid4().hex
    document = json.dumps({'title': 'Infrastructure recovery probe',
                           'markdown': 'Markdown recovery check.\n\n$$x^2+1=2$$'}).encode()
    data = (f'--{boundary}\r\nContent-Disposition: form-data; name="payload"; filename="probe.json"\r\n'
            'Content-Type: application/json\r\n\r\n').encode() + document + f'\r\n--{boundary}--\r\n'.encode()
    raw = request(url.rstrip('/') + '/v1/renderers/markdown/v1/render', data,
                  'multipart/form-data; boundary=' + boundary, limit=2 * 1024 * 1024, timeout=timeout)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        manifest_info = archive.getinfo('manifest.json')
        if manifest_info.file_size > 65536:
            raise ValueError('oversized render manifest')
        manifest = json.loads(archive.read(manifest_info))
        pages = manifest.get('pages', [])
        evidence = manifest.get('evidence', {})
        if (manifest.get('renderer') != 'markdown' or not 1 <= len(pages) <= 2
                or evidence.get('math_preserved') is not True or evidence.get('math_count') != 1):
            raise ValueError('unverified formula render')
        for page in pages:
            name = page.get('name', '')
            if not re.fullmatch(r'page-\d+\.png', name):
                raise ValueError('invalid probe page')
            info = archive.getinfo(name)
            if not 24 <= info.file_size <= 2 * 1024 * 1024:
                raise ValueError('probe PNG exceeds budget')
            with archive.open(info) as image:
                header = image.read(24)
            if header[:8] != b'\x89PNG\r\n\x1a\n':
                raise ValueError('invalid probe PNG')
            width, height = struct.unpack('>II', header[16:24])
            if not (0 < width * height <= 8_000_000):
                raise ValueError('invalid probe image dimensions')
    return {'ok': True, 'pages': len(pages), 'math_count': 1}


def local_paragraph_render():
    """Exercise the Slack-owned path, including a fractional document tail.

    This is opt-in coverage, not proof from an unrelated HTTP render. The long
    first structure moves the final list beyond the viewport; both are checked
    by the real source/math/clip/PNG validators and bounded renderer lifecycle.
    No cache, business history, uploads or Slack writes are involved.
    """
    from cortex_slack.math.layout import Paragraph
    from cortex_slack.math.paragraph import render_paragraphs
    from cortex_slack.math.service import RenderError
    sources = ['检查 $x^2$。' + '\n保留正文。' * 31,
               '- `BN`：批归一化；$\\operatorname{Mish}(t)=t\\tanh(\\ln(1+e^t))$：逐元素激活函数。\n'
               '- 最后一个卷积也宽 3、补零 1，含可学习偏置。\n'
               '- $\\operatorname{vec}$：按代码的通道优先顺序展开为 1088 维。\n'
               '- $W\\in\\mathbb R^{1024\\times1088}$、$b\\in\\mathbb R^{1024}$：可学习的线性层参数。\n'
               '- $z(s)$：供后续动作价值头使用的整盘面向量。网络实现。\n']
    try:
        async def run():
            return await asyncio.wait_for(render_paragraphs({}, [Paragraph(source) for source in sources]), 45)
        groups = asyncio.run(run())
    except Exception as exc:
        return {'ok': False, 'error': 'render_probe_timeout' if isinstance(exc, TimeoutError)
                else 'invalid_render_artifact' if isinstance(exc, RenderError) else 'render_probe_failed',
                'exception_type': type(exc).__name__}
    pages = [page for group in groups for page in (group if isinstance(group, list) else [group])]
    return {'ok': True, 'structures': len(groups), 'pages': len(pages),
            'dimensions': [[width, height] for _, width, height in pages]}


def probe(service, functional=False):
    validate(service)
    signature = hashlib.sha256(json.dumps(service, sort_keys=True).encode()).hexdigest()
    if service['kind'] == 'reported':
        if functional and service.get('recovery'):
            # One-shot operations are not periodically health-polled. Only an
            # explicit functional check can consume their actual result proof.
            checks = [json_check(check, 'heartbeat-json', error_codes=service.get('error_codes', []))
                      for check in service['recovery']]
            ok = all(check['ok'] for check in checks)
            return {'ok': ok, 'checked_at': time.time(), 'inconclusive': not ok,
                    'kind': 'reported', 'verification_scope': 'functional',
                    'functional': True, 'verification': {'ok': ok, 'checks': checks},
                    'functional_verified': ok, 'definition_sha256': signature}
        return {'ok': None, 'checked_at': time.time(), 'inconclusive': True, 'kind': 'reported',
                'verification_scope': 'intake-only', 'functional_verified': False,
                'error': 'caller_report_only', 'definition_sha256': signature}
    if service['kind'] != 'markdown':
        checks = [json_check(check, service['kind'], error_codes=service.get('error_codes', []))
                  for check in service['health']]
        result = {'checked_at': time.time(), 'ok': all(c['ok'] for c in checks),
                  'health': checks, 'functional': functional, 'kind': service['kind'],
                  'definition_sha256': signature,
                  'verification_scope': service.get('verification_scope', 'functional')}
        if not result['ok']:
            result.update(stage='health_probe', reported_failure=next(c['error'] for c in checks if not c['ok']))
            classified = next((c['diagnostics']['error'] for c in checks if not c['ok']
                               and c.get('diagnostics', {}).get('error') in service.get('error_codes', [])), None)
            if classified:
                result.update(reported_failure=classified, outcome='degraded', impact='verification_failed')
        if result['ok'] and functional:
            if service.get('verification_scope') == 'availability':
                result['verification'] = {'ok': False, 'error': 'functional_check_not_configured'}
            else:
                verified = [json_check(check, service['kind'], timeout=service.get('functional_timeout_seconds',25),
                                       error_codes=service.get('error_codes', []))
                            for check in service['functional']]
                result['verification'] = {'ok': all(c['ok'] for c in verified), 'checks': verified}
                result['ok'] = result['verification']['ok']
                if any(c.get('http_status') == 429 for c in verified):
                    result['inconclusive'] = True
                elif not result['ok']:
                    result.update(stage='functional_probe',outcome='degraded',impact='verification_failed',
                                  reported_failure=next(c['error'] for c in verified if not c['ok']))
        result['functional_verified'] = function_verified(service, result)
        return result
    result = {'checked_at': time.time(), 'backend': endpoint(service['backend']),
              'published': endpoint(service['url']), 'definition_sha256': signature}
    result['ok'] = result['backend']['ok'] and result['published']['ok']
    if not result['ok']:
        result.update(stage='health_probe',reported_failure=next(
            c['error'] for c in (result['backend'],result['published']) if not c['ok']))
    if result['ok'] and functional:
        timeout=service.get('functional_timeout_seconds',25)
        try:
            result['render'] = formula_render(service['url'],timeout=timeout)
        except Exception as exc:
            # A busy renderer is inconclusive, not another outage or a recovery.
            status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
            if hasattr(exc, 'close'):
                exc.close()
            reason=getattr(exc,'reason',exc)
            error=('renderer_busy' if status==429 else 'render_probe_timeout' if isinstance(reason,TimeoutError)
                   else 'render_http_error' if status else 'invalid_render_artifact'
                   if isinstance(exc,(ValueError,KeyError,zipfile.BadZipFile)) else 'render_probe_failed')
            result['render'] = {'ok': False, 'error':error,'exception_type':type(exc).__name__,
                                'timeout_seconds':timeout}
            if status:result['render']['http_status']=status
            result['ok'] = False
            if status!=429:
                result.update(stage='functional_probe',outcome='degraded',impact='verification_failed',reported_failure=error)
        if service.get('local_paragraphs'):
            result['local_paragraphs'] = local_paragraph_render()
            if not result['local_paragraphs']['ok']:
                result['ok'] = False
                result.update(stage='paragraph_preflight', outcome='degraded', impact='verification_failed',
                              reported_failure=result['local_paragraphs']['error'])
    result['functional'] = functional
    return result


def function_verified(service, checks):
    return bool(checks.get('ok') is True and service.get('verification_scope', 'functional') == 'functional' and
                (not service.get('local_paragraphs') or checks.get('local_paragraphs', {}).get('ok') is True) and
                checks.get('functional') and (checks.get('render', {}).get('ok')
                if service['kind'] == 'markdown' else checks.get('verification', {}).get('ok')))


def install(db):
    db.execute('''create table if not exists service_health(name text primary key,
        state text not null, event_id text, checked_at real not null, checks text not null)''')


def recovery_predates_fault(checks, fault_at):
    """Compare evidence generation, not when an asynchronous result is consumed."""
    if checks['checked_at'] <= fault_at:return True
    documents = checks.get('health', []) + checks.get('verification', {}).get('checks', [])
    return any(c.get('heartbeat_at', float('inf')) <= fault_at or
               c.get('evidence_at', float('inf')) <= fault_at for c in documents)


def retract_stale_recoveries(store, policy, service):
    """Keep legacy receipts; include cases superseded by a newer failure pointer."""
    events = store.db.execute("""select e.*,s.case_id from events e join sources s on s.event=e.id
        where e.state='recovered' and json_extract(e.payload,'$.service')=?""",
        (service['name'],)).fetchall()
    for event in events:
        payload, old = json.loads(event['payload']), json.loads(event['checks'])
        fault_at = payload.get('last_observed_at', payload['observed_at'])
        if not recovery_predates_fault(old, fault_at):continue
        checks = {'ok': False, 'checked_at': fault_at,
                  'reported_failure': payload['diagnostic']['error'],
                  'invalidated_recovery': old, 'recovered': False}
        store.db.execute("update events set state='reported',checks=?,checks_count=3 where id=?",
                         (json.dumps(checks), event['id']))
        store.db.execute("update cases set state='open',updated=? where id=?", (time.time(), event['case_id']))
        # Never replace the newer follow-up fault's service-health pointer.
        store.db.execute("update service_health set state='failed',checked_at=?,checks=? where name=? and event_id=?",
                         (fault_at, json.dumps(checks), service['name'], event['id']))
        store.enqueue('recovery-invalidated:'+event['id'], event['case_id'], policy['channel'], 'correction',
            f"服务 {payload['service']} 的先前恢复结论已撤回：检查或健康快照早于本次故障，"
            '不能作为故障后的恢复证据。原故障与已发送的恢复消息均保留，事故重新打开；'
            '等待故障后有效的功能复测。未重放原业务请求。')


def observed(store, cfg, policy, service, checks, *, source=None, observation=None):
    """Durable transition, grouped outage and immediate root; no model-gated checks."""
    validate(service)
    # Serialize against caller failure intake, including the read of its latest
    # fault. A probe runs outside this transaction and may have started earlier.
    with store.db:
        if not store.db.in_transaction:store.db.execute('begin immediate')
        _observed(store, cfg, policy, service, checks, source=source, observation=observation)


def refine_failure_classification(store, policy, service, key, payload, checks, *, preserve_recovery=False):
    """Refine a generic intake without inventing a second failure observation."""
    row=store.db.execute('select payload,checks from events where id=?',(key,)).fetchone()
    old=json.loads(row['payload'])
    identity=('team','channel','message_ts','source_event')
    if any(old.get(k)!=payload.get(k) for k in identity):
        raise ValueError('service observation identity mismatch')
    before,after=old['diagnostic']['error'],payload['diagnostic']['error']
    classification_changed=(before!=after and before in ('operation_failed','service_unavailable')
                            and after in service.get('error_codes',[]))
    details=payload['diagnostic'].get('details')
    details_changed=bool(details is not None and details!=old['diagnostic'].get('details'))
    if not classification_changed and not details_changed:
        return False
    correction={'previous_error':before,'at':time.time()}
    if classification_changed:
        old['diagnostic'].update(payload['diagnostic'])
    elif details_changed:
        old['diagnostic']['details']=details
    old['classification_correction']=correction
    if payload.get('component_version')!='unknown':old['component_version']=payload['component_version']
    prior=json.loads(row['checks'] or '{}')
    refined=({**prior,'classification_correction':correction} if preserve_recovery else
             {**prior,**checks,'checked_at':old['observed_at'],'classification_correction':correction})
    store.db.execute('update events set payload=?,checks=? where id=?',
                     (json.dumps(old),json.dumps(refined),key))
    # A late classification supplement must not replace a newer fault pointer.
    if not preserve_recovery:
        store.db.execute('update service_health set checks=? where name=? and event_id=?',
                         (json.dumps(refined),service['name'],key))
    case=store.db.execute('select case_id from sources where event=?',(key,)).fetchone()
    if case:
        source=f"https://app.slack.com/archives/{old['channel']}/p{old['message_ts'].replace('.','')}"
        from cortex_slack.incidents.infra_incidents import failure_details
        # One pending supplement per episode: retry diagnostics update in place.
        text=(f"故障信息补充：{service['name']} 的[原消息]({source})，阶段 `{old['diagnostic']['stage']}`。\n"
              +(f"分类 `{before}` → `{after}`。\n" if classification_changed else '')
              +failure_details(details))
        store.enqueue('classification:'+key+':'+after,case[0],policy['channel'],'correction',text)
        store.db.execute("update outbox set text=? where id=? and state='pending'",
                         (text,'classification:'+key+':'+after))
    return True


def _observed(store, cfg, policy, service, checks, *, source=None, observation=None):
    retract_stale_recoveries(store, policy, service)
    previous = store.db.execute('select * from service_health where name=?', (service['name'],)).fetchone()
    checks = dict(checks)
    if previous and previous['state'] == 'failed' and checks.get('ok') is True:
        event = store.db.execute('select payload from events where id=?', (previous['event_id'],)).fetchone()
        fault = json.loads(event[0]) if event else None
        if fault and recovery_predates_fault(checks, fault.get('last_observed_at', fault['observed_at'])):
            return # Keep failed state; the next scheduled check obtains new evidence.
    if function_verified(service, checks):
        checks['last_functional_success'] = {'at': checks['checked_at'],
            'definition_sha256': checks.get('definition_sha256'),
            'evidence': checks.get('render', checks.get('verification'))}
    elif previous:
        old = json.loads(previous['checks'])
        if old.get('definition_sha256') == checks.get('definition_sha256') and old.get('last_functional_success'):
            checks['last_functional_success'] = old['last_functional_success']
    current_ok = checks.get('ok') is True
    if current_ok:
        if previous and previous['state'] == 'failed':
            if not function_verified(service, checks):
                store.db.execute('update service_health set checked_at=?, checks=? where name=?',
                                 (checks['checked_at'], json.dumps(checks), service['name']))
                store.db.commit()
                return
        store.db.execute('insert or replace into service_health values(?,?,?,?,?)',
                         (service['name'], 'healthy', previous['event_id'] if previous else None,
                          checks['checked_at'], json.dumps(checks)))
        if function_verified(service, checks):
            # A legacy false closure may have left a separate follow-up case.
            # Reconcile all this service's open cases with the same newer proof,
            # retaining each thread; commit the pointer and all receipts together.
            events = store.db.execute("""select e.* from events e join sources s on s.event=e.id
                join cases c on c.id=s.case_id where c.state='open'
                and json_extract(e.payload,'$.service')=?""", (service['name'],)).fetchall()
            for event in events:
                fault = json.loads(event['payload'])
                if not recovery_predates_fault(checks, fault.get('last_observed_at', fault['observed_at'])):
                    store.recovered(event, {'recovered': True, **checks}, policy, commit=False)
        return
    # HTTP 429 on a recovery render is not a fresh service failure.
    if ((checks.get('render', {}).get('error') == 'renderer_busy'
         and checks.get('local_paragraphs', {}).get('ok') is not False) or checks.get('inconclusive')):
        return
    if previous and previous['state'] == 'failed' and not observation:
        store.db.execute('update service_health set checked_at=?, checks=? where name=?',
                         (checks['checked_at'], json.dumps(checks), service['name']))
        store.db.commit()
        return
    key = 'service:' + service['name'] + ':' + (hashlib.sha256(observation.encode()).hexdigest()[:24]
                                               if observation else uuid.uuid4().hex)
    source = reference(source or service['source'])
    team, channel, message_ts = source.split(':')
    if team != cfg['team_id']:
        raise ValueError('service observation team mismatch')
    payload = {'component': service['name'], 'service': service['name'], 'team': team,
               'channel': channel, 'message_ts': message_ts, 'source_event': observation or key,
               'observed_at': checks['checked_at'], 'diagnostic': {'stage': 'service', 'error': 'service_unavailable'}}
    payload['outcome'] = checks.get('outcome', 'failed')
    if service.get('incident_group'):
        payload['incident_group'] = service['incident_group']
    if 'occurrences' in checks:
        count, last = checks['occurrences'], checks['last_observed_at']
        if type(count) is not int or count < 1 or not positive(last) or last < checks['checked_at']:
            raise ValueError('invalid cumulative incident count')
        payload.update(occurrences=count, last_observed_at=last)
    payload['component_version'] = checks.get('component_version', 'unknown')
    payload['diagnostic'].update(stage=checks.get('stage', 'service'),
                                 error=checks.get('reported_failure', 'service_unavailable'),
                                 impact=checks.get('impact', 'unavailable'))
    if checks.get('details') is not None:
        payload['diagnostic']['details'] = checks['details']
    changed = store.db.execute("insert or ignore into events(id,payload,state,checks,due,created,error) values(?,?,'checking',null,?,?,null)",
                               (key, json.dumps(payload), time.time(), time.time())).rowcount
    if changed:
        # attach commits the event, active outage and root outbox together.
        # A daemon crash must not leave an open case without a recovery pointer.
        store.db.execute('insert or replace into service_health values(?,?,?,?,?)',
                         (service['name'], 'failed', key, checks['checked_at'], json.dumps(checks)))
        event = store.db.execute('select * from events where id=?', (key,)).fetchone()
        store.attach(event, checks, policy, cfg)
        return
    else:
        # An idempotent replay of an already resolved report cannot reopen it.
        prior = store.db.execute('''select e.state,c.state from events e
            left join sources s on s.event=e.id left join cases c on c.id=s.case_id where e.id=?''', (key,)).fetchone()
        if 'recovered' in tuple(prior):
            # Historical failure classification is independent of recovery.
            # Do not replace the recovery proof or today's service snapshot.
            refine_failure_classification(store,policy,service,key,payload,checks,preserve_recovery=True)
            return
        # Same stable episode, larger monotonic count: preserve original time,
        # identity and source; do not invent one event/message per retry.
        existing = store.db.execute('select payload from events where id=?', (key,)).fetchone()
        old = json.loads(existing[0])
        if payload.get('occurrences', 1) > old.get('occurrences', 1):
            if any(old[k] != payload[k] for k in ('team','channel','message_ts','source_event')):
                raise ValueError('service observation identity mismatch')
            if payload['last_observed_at'] < old.get('last_observed_at', old['observed_at']):
                raise ValueError('cumulative failure time regressed')
            old.update(occurrences=payload['occurrences'], last_observed_at=payload['last_observed_at'])
            if service.get('incident_group'):old['incident_group']=service['incident_group']
            store.db.execute('update events set payload=? where id=?', (json.dumps(old), key))
            store.db.execute('update service_health set checked_at=?,checks=? where name=? and event_id=?',
                             (payload['last_observed_at'], json.dumps(checks), service['name'], key))
        elif service.get('incident_group') and not old.get('incident_group'):
            old['incident_group']=service['incident_group']
            store.db.execute('update events set payload=? where id=?', (json.dumps(old), key))
        if refine_failure_classification(store,policy,service,key,payload,checks):
            return
        # Repeating the same observation is not a new state transition. Preserve
        # richer classification evidence and any newer service-health pointer.
        return


def validate_repair(repair):
    """Validate transport/provenance, not the meaning of an owner's permission."""
    if repair.get('mode') != 'automatic_reversible':
        raise ValueError('invalid incident repair mode')
    reference(repair.get('source'))
    if 'instruction' in repair:
        if not isinstance(repair['instruction'], str) or not repair['instruction'].strip():
            raise ValueError('missing owner repair instruction')
        if not isinstance(repair.get('sources'), list) or not repair['sources']:
            raise ValueError('missing owner repair instruction sources')
        for source in repair['sources']:
            reference(source)
    return repair


def authorization(policy, components):
    repair = policy.get('repair', {})
    if not repair:
        return None
    validate_repair(repair)
    return {**{k:v for k,v in repair.items() if k != 'components'},
            'components': sorted(set(components))}
