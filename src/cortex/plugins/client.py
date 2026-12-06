"""Transport and file handling shared by the lightweight Cortex clients."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import sys

from .policy import is_public_or_bridge_context


class _ClientConfig:
    def __init__(self, *, default_ingress, private_token_file, transport_dir, token_resolver=None):
        self.default_ingress = default_ingress
        self.private_token_file = private_token_file
        self.transport_dir = transport_dir
        self.token_resolver = token_resolver


_config = None


def configure_client(**settings):
    global _config
    _config = _ClientConfig(**settings)


def _gateway():
    return os.environ.get('CORTEX_PUBLISHED_INGRESS') or (_config.default_ingress if _config else None)


class Failure(Exception):
    def __init__(self, error, status, detail, code):
        super().__init__(error)
        self.data = {'error': error, 'http_status': status, 'detail': detail}
        self.code = code


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault('allow_abbrev', False)
        super().__init__(*args, **kwargs)

    def error(self, message):
        raise Failure('invalid_arguments', None, message, 2)


def run(main):
    try:
        result = main()
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Failure as error:
        print(json.dumps(error.data, ensure_ascii=False), file=sys.stderr)
        return error.code
    except (ValueError, KeyError, OSError) as error:
        guarded = bool(os.environ.get('CORTEX_PLUGIN_WORKSPACE'))
        # Avoid exposing a pathname or host OS error in the public bridge.
        detail = 'File must be accessible within the workspace' if guarded and isinstance(error, OSError) else str(error)
        print(json.dumps({'error': 'invalid_input', 'http_status': None, 'detail': detail}, ensure_ascii=False), file=sys.stderr)
        return 2


def active_token(explicit=None, *, resolver=None):
    token = explicit or os.environ.get('CORTEX_TASK_TOKEN')
    if token or not os.environ.get('CORTEX_SESSION_ID'):
        return token
    if resolver is None:
        resolver = _config.token_resolver if _config else None
    if resolver is None:
        from ..task_identity import resolve_task_token
        resolver = resolve_task_token
    return resolver() or None


def payload(args, fields=None):
    raw = (sys.stdin.read() if getattr(args, 'stdin', False)
           else getattr(args, 'json', None))
    result = json.loads(raw) if raw is not None else {}
    if not isinstance(result, dict):
        raise ValueError('JSON payload must be an object')
    for name, value in (fields or {}).items():
        if value is not None:
            result[name] = value
    return result


def json_args(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--json', help='JSON object')
    group.add_argument('--stdin', action='store_true', help='Read JSON from stdin')


def segment(value):
    from urllib.parse import quote
    if not value or value in {'.', '..'} or any(c in value for c in '/\\'):
        raise ValueError('Expected a single path component')
    return quote(value, safe='')


def multipart(parts):
    from uuid import uuid4
    boundary = uuid4().hex
    chunks = []
    for name, content in parts.items():
        mime = 'application/json' if name == 'payload' else 'application/octet-stream'
        if not all(c.isascii() and (c.isalnum() or c in '._-') for c in name):
            raise ValueError('Invalid multipart field')
        chunks.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="upload.json"\r\n'
                       f'Content-Type: {mime}\r\n\r\n'.encode(), content, b'\r\n'))
    chunks.append(f'--{boundary}--\r\n'.encode())
    return b''.join(chunks), 'multipart/form-data; boundary=' + boundary


class NoRedirect:
    @staticmethod
    def handler():
        from urllib.request import HTTPRedirectHandler

        class RejectRedirect(HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        return RejectRedirect()


def _transport():
    if _config and _config.transport_dir is not None:
        directory = str(_config.transport_dir)
        if directory not in sys.path:
            sys.path.insert(0, directory)
        from managed_http import opener, report_failure
        return opener, report_failure

    from urllib.request import ProxyHandler, build_opener

    def report_failure(_url, **_fields):
        pass

    return lambda: build_opener(ProxyHandler({})), report_failure


@contextmanager
def request(path, *, base=None, token=None, ingress=True, method='GET',
            query=None, body=None, form=None, parts=None, headers=None, timeout=90):
    import urllib.error
    import urllib.parse
    import urllib.request
    base = base or _gateway()
    if not base:
        raise ValueError('No plugin gateway configured')
    opener, report_failure = _transport()

    if os.environ.get("CORTEX_PLUGIN_WORKSPACE") and not ingress:
        raise ValueError("Operation is not available in this context")
    if not path.startswith('/') or path.startswith('//') or '\\' in path or '?' in path or '#' in path:
        raise ValueError('Expected an origin-relative API path')
    if ingress:
        origin = urllib.parse.urlsplit(base)
        from ipaddress import ip_address
        if (origin.scheme != 'http' or not origin.hostname or not ip_address(origin.hostname).is_loopback or not origin.port or
                origin.username or origin.password or origin.path not in {'', '/'} or origin.query or origin.fragment):
            raise ValueError('Invalid configured plugin gateway')
    url = base.rstrip('/') + path
    params = {k: v for k, v in (query or {}).items() if v is not None}
    if params:
        url += '?' + urllib.parse.urlencode(params, doseq=True)
    data, mt = None, None
    if parts is not None:
        data, mt = multipart(parts)
    elif form is not None:
        data, mt = urllib.parse.urlencode(form).encode(), 'application/x-www-form-urlencoded'
    elif body is not None:
        data, mt = json.dumps(body, ensure_ascii=False).encode(), 'application/json'
    headers = {**(headers or {}), **({'Content-Type': mt} if mt else {})}
    credential = active_token(token)
    if credential:
        headers['X-Cortex-Task'] = credential
    elif 'CORTEX_SESSION_ID' in os.environ or 'CORTEX_TASK_TOKEN' in os.environ:
        raise ValueError('No active task lease; call from the current task')
    elif ingress and _config and base == _config.default_ingress and not (is_public_or_bridge_context() or os.environ.get('CORTEX_SESSION_ID') or os.environ.get('CORTEX_TASK_HTTP_PROXY') == 'managed'):
        try:
            private = _config.private_token_file.read_text().strip()
        except OSError:
            private = ''
        if private:
            headers['X-Service-Ingress-Private'] = private
    elif not ingress:
        raise ValueError('No active task lease; provide --token or call from the current task')
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    client = opener()
    client.add_handler(NoRedirect.handler())
    try:
        response = client.open(req, timeout=timeout)
    except urllib.error.HTTPError as error:
        with error:
            detail = _decode(error.read())
        if ingress:
            report_failure(url, http_status=error.code)
        raise Failure('http_error', error.code, detail, 3 if error.code >= 500 else 2) from None
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, 'reason', error)
        if ingress:
            exit_code = 28 if isinstance(reason, TimeoutError) else 7 if isinstance(reason, ConnectionRefusedError) else 0
            report_failure(url, curl_exit=exit_code)
        raise Failure('transport_error', None, str(reason), 3) from None
    with response:
        yield response


def _decode(data):
    text = data.decode(errors='replace')
    try:
        return json.loads(text)
    except ValueError:
        return text


def get_result(path, **kwargs):
    with request(path, **kwargs) as response:
        result = _decode(response.read())
        if isinstance(result, dict) and result.get('logged_in') is False:
            if kwargs.get('ingress', True):
                _, report_failure = _transport()
                report_failure((kwargs.get("base") or _gateway()).rstrip("/") + path, http_status=response.status, logged_in=False)
            raise Failure('not_logged_in', response.status, result, 3)
        return result


@contextmanager
def file_path(raw, mode='rb'):
    """Open only regular files; bridge paths are resolved by dir-fd, never by check-then-open."""
    path = Path(raw)
    root_text = os.environ.get('CORTEX_PLUGIN_WORKSPACE')
    writing = mode == 'wb'
    if not root_text:
        if writing:
            path.parent.mkdir(parents=True, exist_ok=True)
        with path.open(mode) as handle:
            yield handle
        return
    root = Path(root_text)
    relative = path.relative_to(root) if path.is_absolute() else path
    if not relative.parts or '..' in relative.parts:
        raise ValueError('File must be inside the workspace')
    import secrets
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = None
    try:
        for part in relative.parts[:-1]:
            if writing:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        name = relative.name
        if writing:
            # Replace the destination directory entry, never follow/modify an existing link.
            temporary = '.cortex-plugin-' + secrets.token_hex()
            source = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        else:
            source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(source, mode) as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (not writing and info.st_nlink > 1):
                raise ValueError('Expected a regular workspace file with no external links')
            yield handle
        if writing:
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
            temporary = None
    finally:
        if temporary:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass
        os.close(fd)


def download(path, output, **kwargs):
    from shutil import copyfileobj
    with file_path(output, 'wb') as destination, request(path, **kwargs) as response:
        copyfileobj(response, destination)
        return {'ok': True, 'output': str(output), 'bytes': destination.tell(),
                'content_type': response.headers.get_content_type()}
