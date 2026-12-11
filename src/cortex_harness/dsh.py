"""Native DSH ACP with official command hooks and observed request consumption."""
from __future__ import annotations

import asyncio
import base64
from importlib.resources import files
import json
from pathlib import Path
import shlex
import shutil
import sys
import tempfile

from .dsh_driver import DshDriver
from .dsh_provider import DEFAULT_DSH_MODEL, configured_key_file, provider as provider_spec, route_provider
from cortex_harness.stream_diff import StreamFileChanges
from cortex_harness.turn_diff import AcpFileChanges
from cortex.harness_registry import HarnessRegistration
from cortex.contracts import CortexError, HarnessEvent, InterruptResult, Part, TurnResult
from .common import task_mcp_args
from .tool_replay import ToolReplay
from .common import (MARKER, Consumption, classify_failure_code, environment, prepare_audio, prompt_for, resolve_agy_guidance,
                     settle, static_system_prompt, steer_notice_for)


# MemoryLoader supplies generation-pinned resources in workers, including when
# this adapter is imported lazily after the checkout has changed.
_HOOK_SOURCE = files(__package__).joinpath('dsh_hook.py').read_bytes()
_OBSERVER_SOURCE = files(__package__).joinpath('dsh_observer.mjs').read_bytes()

# One prompt sentence per image: an inline batch is validated by dsh-acp and by
# the attachment store behind it, so a host-side cap keeps one huge image from
# turning the whole turn into an ACP invalid-params failure.
INLINE_IMAGE_MAX_BYTES = 8 * 1024 * 1024
INLINE_IMAGE_TOTAL_BYTES = 24 * 1024 * 1024
MCP_TASK_TOOL_PREFIX = 'mcp__cortex_task__'
# A rebuilt native session has no earlier turns; say so once instead of letting
# the model assume continuity it cannot observe.
RESUME_REBUILD_NOTICE = (
    '[Cortex] The previous native session could not be resumed and a fresh one was '
    'created; earlier native turns are not part of this session. Continue from the '
    'current request and the Cortex task records.'
)


def _inline_image_blocks(items):
    """Return ACP image blocks for this turn, or [] when they cannot be inline."""
    from cortex.files import sniff_image_mime_path

    blocks, total = [], 0
    for item in items:
        for part in item.parts:
            if part.kind != 'image':
                continue
            if not part.path:
                return []
            path = Path(part.path)
            try:
                size = path.stat().st_size
            except OSError:
                return []
            media_type = part.media_type or sniff_image_mime_path(path)
            if (size <= 0 or size > INLINE_IMAGE_MAX_BYTES or total + size > INLINE_IMAGE_TOTAL_BYTES
                    or not media_type.startswith('image/')):
                return []
            try:
                data = base64.b64encode(path.read_bytes()).decode('ascii')
            except OSError:
                return []
            total += size
            blocks.append({'type': 'image', 'mimeType': media_type, 'data': data})
    return blocks


class SteerBridge:
    def __init__(self, owner):
        self.owner = owner
        self.directory = None
        self.server = None
        self.pending = []
        self.socket_path = None
        self.closing = False

    async def start(self, directory=None):
        if self.server:
            return
        # DSH workspace-write replaces /tmp with a private tmpfs. Put the
        # hook executable and socket in the workspace so the sandboxed hook
        # can still reach the live Cortex bridge. Other modes keep /tmp.
        parent = str(directory) if directory else None
        self.directory = Path(tempfile.mkdtemp(prefix='.cortex-dsh-', dir=parent))
        self.socket_path = self.directory / 's.sock'
        self.server = await asyncio.start_unix_server(self.handle, path=self.socket_path)

    def _owns(self, session_id):
        owner = self.owner.native_session_id
        return bool(owner) and session_id == owner

    def hook(self, event, session_id):
        if not self._owns(session_id) or self.closing or not self.pending:
            return {}
        if event not in {'PostToolUse', 'Stop'}:
            return {}
        text = '\n\n'.join(self.pending)
        self.pending.clear()
        if event == 'PostToolUse':
            return {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': text}}
        return {'decision': 'block', 'reason': text}

    async def handle(self, reader, writer):
        try:
            async def record():
                chunks = []
                while True:
                    chunk = await reader.read(65536)
                    if not chunk:
                        raise ConnectionError('Incomplete DSH observer record')
                    chunks.append(chunk)
                    if b'\n' in chunk:
                        return b''.join(chunks).split(b'\n', 1)[0]
            raw = await asyncio.wait_for(record(), 10)
            value = json.loads(raw)
            action = value.get('action')
            response = {}
            if action == 'hook':
                response = self.hook(value.get('event'), value.get('sessionId'))
            elif action in {'request', 'tool'}:
                if not self._owns(value.get('sessionId')):
                    response = {'ignored': 'other_session'}
                elif action == 'request':
                    await self.owner.confirm(value.get('ids', []))
                else:
                    self.owner.side_effects = self.owner._tool_replay.observe({
                        'toolCallId': value.get('callId'), 'name': value.get('name'),
                        'rawInput': value.get('arguments'),
                        'status': ('in_progress' if value.get('stage') == 'before'
                                   else 'failed' if value.get('isError') else 'completed')})
                    changes = getattr(self.owner, 'stream_file_changes', None)
                    if changes is not None:
                        payload = {'stepIdx': value.get('callId'),
                                   'toolCall': {'name': value.get('name'), 'args': value.get('arguments')},
                                   'error': value.get('isError', False)}
                        if value.get('stage') == 'before':
                            changes.before(payload)
                        elif value.get('stage') == 'after':
                            changes.after(payload)
                    if value.get('stage') != 'after':
                        # The native observer has the real tool identity and
                        # arguments; ACP can label even Bash merely "other".
                        # Use the same native call ID so its later ACP result
                        # completes this call instead of making a second card.
                        await self.owner.progress('', phase='tool', update={
                            'toolCallId':value.get('callId'), 'name':value.get('name'),
                            'title':value.get('name'), 'rawInput':value.get('arguments'),
                            'kind':'execute' if value.get('name')=='bash' else 'other',
                            'status':'in_progress'})
            writer.write((json.dumps(response, ensure_ascii=False) + '\n').encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def close(self):
        self.closing = True
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        if self.directory:
            shutil.rmtree(self.directory)
            self.directory = None


class HookedDriver(DshDriver):
    def __init__(self, *args, bridge, **kwargs):
        super().__init__(*args, **kwargs)
        self.bridge = bridge

    def _hooks_codex_specifier(self) -> str:
        exe = Path(self.executable)
        resolved = exe.resolve() if exe.exists() else exe
        if resolved.name == 'dsh' and resolved.parent.name == 'bin':
            candidate = resolved.parents[1] / 'node_modules/@deepseek-ai/dsh-hooks-codex/lib/index.js'
            if candidate.is_file():
                return str(candidate)
        return '@deepseek-ai/dsh-hooks-codex'

    def _write_patch_file(self):
        patch = super()._write_patch_file()
        # Materialize only these tiny protocol helpers, not a source snapshot.
        # A long-running DSH subprocess then never opens a switched checkout file.
        hook = (self.bridge.directory or self._runtime_dir) / 'hook.py'
        hook.write_bytes(_HOOK_SOURCE)
        observer = self._runtime_dir / 'observer.mjs'
        observer.write_bytes(_OBSERVER_SOURCE)
        hook_config = self._runtime_dir / 'hooks.json'
        commands = {event: [{'hooks': [{'type': 'command', 'command': shlex.join(
                    [sys.executable, '-S', str(hook), str(self.bridge.socket_path), event]), 'timeout': 10}]}]
                    for event in ('PostToolUse', 'Stop')}
        hook_config.write_text(json.dumps({'hooks': commands}))
        hooks_spec = self._hooks_codex_specifier()
        with patch.open('a') as stream:
            stream.write('- insert:\n')
            stream.write('    - id: cortex-hooks\n      name: ' + json.dumps(hooks_spec) + '\n      config:\n')
            stream.write('        configPath: ' + json.dumps(str(hook_config)) + '\n')
            stream.write('        model: ' + json.dumps(self.wire_model) + '\n')
            stream.write('    - id: cortex-consumption\n      name: ' + json.dumps(str(observer)) + '\n      config:\n')
            stream.write('        socketPath: ' + json.dumps(str(self.bridge.socket_path)) + '\n')
        return patch


class DshHarness(Consumption):
    def __init__(self, *, driver_factory=HookedDriver, transcriber=None):
        super().__init__()
        self._tool_replay = ToolReplay('dsh')
        self.driver_factory, self.transcriber = driver_factory, transcriber
        self.driver = None
        self.bridge = SteerBridge(self)
        self.session = None
        self.turn_id = None
        self.run_task = None
        self.terminal = False
        self.cancel_requested = False
        self.resume_recovered = None

    @staticmethod
    def mcp_servers(session):
        """The task MCP plus the workspace's own published MCP servers.

        The task server mirrors the AGY adapter's single definition; the
        workspace servers come from `.agents/mcp_config.json` through the same
        host policy AGY reads, so no list is duplicated here.
        """
        cfg = session.config
        servers = []
        task_http = cfg.get('native_http_context') or {}
        if task_http.get('database') and task_http.get('session_id'):
            servers.append({
                'name': 'cortex_task', 'command': sys.executable,
                'args': task_mcp_args(task_http),
                'env': {},
            })
        for spec in cfg.get('native_mcp_servers') or ():
            if not isinstance(spec, dict):
                continue
            name = str(spec.get('name') or '')
            command = str(spec.get('command') or '')
            if not name or not command:
                continue
            servers.append({
                'name': name, 'command': command,
                'args': [str(value) for value in (spec.get('args') or ())],
                'env': {str(k): '' if v is None else str(v)
                        for k, v in (spec.get('env') or {}).items()},
            })
        return servers

    async def start(self, session):
        cfg = session.config
        # Only the turn that recreated the native session carries the notice.
        self.resume_recovered = None
        sandbox = cfg.get('sandbox', 'danger-full-access')
        provider = route_provider(cfg)
        route = cfg.get('harnesses', {}).get('dsh', {})
        route = route if isinstance(route, dict) else {}
        model = cfg.get('model') or route.get('model') or DEFAULT_DSH_MODEL
        context_window = cfg.get('context_window', route.get('context_window'))
        max_tokens = cfg.get('max_tokens', route.get('max_tokens'))
        servers = self.mcp_servers(session)
        fence = None
        if cfg.get('public') and sandbox != 'danger-full-access':
            fence = cfg.get('dsh_public_fence')
            if not fence or not fence.get('rules'):
                # A public group must never run with host reads or host network.
                raise CortexError('public_isolation_unavailable',
                                  'public DSH session has no sealed filesystem policy',
                                  category='harness')
        # The isolated per-group DSH home owns the native store: changing it
        # must restart the native process instead of reusing a conversation
        # that lives in the previous home.
        private_project = cfg.get('native_project_dir') if not cfg.get('public') else None
        from .dsh_provider import model_capabilities
        from .dsh_driver import upstream_model_id
        from cortex.web_authority import current_web_authorizer
        spec = provider_spec(provider, cfg)
        modalities, efforts = model_capabilities(spec, upstream_model_id(model, spec.name), cfg)
        managed_web = 'managed_capabilities' in cfg
        web_authorizer = current_web_authorizer.get() if managed_web else None
        loaded = (str(Path(session.workspace).resolve()), cfg.get('effort'),
                  cfg.get('base_instructions'), cfg.get('developer_instructions'), sandbox,
                  model, provider, context_window, max_tokens, cfg.get('dsh_home'),
                  json.dumps(modalities), json.dumps(efforts, sort_keys=True), managed_web,
                  json.dumps(servers, sort_keys=True),
                  json.dumps(fence, sort_keys=True) if fence else None,
                  cfg.get('public_web_search', True) if fence else None, private_project)
        if self.driver:
            if (getattr(self, '_loaded_base', None) == loaded
                    and session.native_session_id == self.native_session_id):
                self.driver.web_authorizer = web_authorizer
                return
            await self.close()
        # bwrap mounts a private tmpfs over /tmp for workspace-write. The
        # hook executable and its Unix socket must therefore live under the
        # workspace for the sandboxed hook to reach Cortex.
        bridge_dir = Path(session.workspace) if sandbox == 'workspace-write' else None
        await self.bridge.start(bridge_dir)
        if fence and bridge_dir is not None:
            # Preserve access to the hook and Unix socket without making their
            # runtime directory writable to sandboxed tools.
            from cortex.sandbox_layout import Layout, Rule
            try:
                layout = Layout.from_wire(fence)
                overlay = Rule(str(self.bridge.directory), 'overlay')
                rules = tuple(sorted((*layout.rules, overlay),
                                     key=lambda rule: (len(Path(rule.path).parts), Path(rule.path))))
                fence = Layout.from_wire(Layout(rules).wire()).wire()
            except BaseException:
                await self.bridge.close()
                raise
        kwargs = {'cwd': session.workspace, 'env': environment(session), 'conversation': session.native_session_id,
                  'system_prompt': static_system_prompt(session), 'bridge': self.bridge,
                  'model': model, 'provider': provider, 'permission_mode': sandbox,
                  'mcp_servers': servers, 'public_fence': fence}
        if managed_web:
            kwargs.update(managed_web=True, web_authorizer=web_authorizer)
        if cfg.get('effort') is not None:
            kwargs['effort'] = cfg['effort']
        if modalities is not None:
            kwargs['input_modalities'] = modalities
        if efforts is not None:
            kwargs['reasoning_efforts'] = efforts
        if fence:
            kwargs['public_web_search'] = cfg.get('public_web_search', True)
        if private_project:
            kwargs['private_project'] = private_project
        if context_window is not None:
            kwargs['context_window'] = context_window
        if max_tokens is not None:
            kwargs['max_tokens'] = max_tokens
        if cfg.get('dsh_home'):
            kwargs['dsh_home'] = cfg['dsh_home']
        if spec.custom is not None:
            kwargs['provider_config'] = cfg
        key_file = configured_key_file(spec, cfg)
        if key_file or cfg.get('api_key_file'):
            kwargs['api_key_file'] = key_file or cfg.get('api_key_file')
        if cfg.get('dsh_executable'):
            kwargs['executable'] = cfg['dsh_executable']
        if cfg.get('native_fork_event'):
            kwargs['strict_resume'] = True
        self.driver = self.driver_factory(**kwargs)
        self.driver.native_guard_bind = getattr(self, 'native_guard_bind', None)
        self.driver.native_creation_guard = getattr(self, 'native_creation_guard', None)
        try:
            self.native_session_id = await self.driver.start()
            self.resume_recovered = getattr(self.driver, 'resume_recovered', None)
            self._loaded_base = loaded
        except BaseException:
            await self.close()
            raise

    def started_data(self, session):
        """Runtime identity reported with `started`; Core rebinds this id."""
        data = {'harness': 'dsh', 'provider': self.driver.provider.name,
                'model': self.driver.model, 'mcp_servers': [s['name'] for s in self.driver.mcp_servers],
                'public_fence': bool(self.driver.public_fence),
                'effort': session.config.get('effort'),
                'applied_effort': getattr(self.driver, 'applied_effort', None),
                'effort_status': getattr(self.driver, 'effort_status', 'unadvertised')}
        if self.resume_recovered:
            data['native_recovery'] = self.resume_recovered
        return data

    def _prompt_payload(self, session, items):
        """Build the turn prompt: task-API naming, guidance, and native images."""
        cfg = session.config
        task_mcp = any(server['name'] == 'cortex_task' for server in self.driver.mcp_servers)
        prefix = MCP_TASK_TOOL_PREFIX if task_mcp else 'cortex_task'
        public = bool(cfg.get('public'))
        has_images = any(part.kind == 'image' for item in items for part in item.parts)
        inline = []
        if has_images:
            caps = (self.driver.init.get('agentCapabilities') or {}).get('promptCapabilities') or {}
            modalities = getattr(self.driver, 'input_modalities', None)
            if caps.get('image') and (modalities is None or 'image' in modalities):
                inline = _inline_image_blocks(items)
        guided = self.with_prompt_receipt(
            session, task_mcp=task_mcp, has_input_images=bool(has_images and not inline))
        guidance = resolve_agy_guidance(
            guided, system_prompt_applied=True, task_mcp=task_mcp,
            has_input_images=bool(has_images and not inline),
            tool_prefix=prefix, file_read_image=not public)
        if self.resume_recovered:
            guidance = '\n\n'.join(filter(None, (RESUME_REBUILD_NOTICE, guidance)))
        text = prompt_for(
            items, guidance, native_images=bool(inline),
            image_tools=bool(has_images and not inline and task_mcp),
            image_uris=bool(has_images and not inline and not task_mcp),
            tool_prefix=prefix)
        return {'sessionId': self.native_session_id,
                'prompt': [{'type': 'text', 'text': text}, *inline]}

    async def _run(self, session, box, emit):
        self.session = session
        items = await prepare_audio(session, box.items, self.transcriber, emit=emit)
        if '_context_tail_metrics' in session.config:
            from cortex.context_rebuild.control import add_hint
            items = add_hint(session, items, session.config['_context_tail_metrics'])
        self.reset(items, emit)
        self._tool_replay = ToolReplay('dsh')
        self.turn_id, self.terminal = box.turn_id, False
        self.submitted = False
        self.bridge.closing = False
        self.bridge.pending.clear()
        file_changes = AcpFileChanges(session.workspace) if self._turn_diff_enabled() else None
        self.stream_file_changes = StreamFileChanges(Path(session.workspace), file_changes.observe) if file_changes is not None else None
        submitted = False
        chunks, segments = [], []
        prompt_task = None
        wait_update = None
        try:
            await self.start(session)
            # Session resume can replay history. The observer identities distinguish
            # this turn's inputs; drain stale ACP presentation updates first.
            while not self.driver._updates.empty():
                self.driver._updates.get_nowait()
            await emit(HarnessEvent('started', native_session_id=self.native_session_id,
                                    data=self.started_data(session)))
            self.init_turn_deadline(session)
            self.submitted = True
            prompt_task = asyncio.create_task(self.driver._request(
                'session/prompt', self._prompt_payload(session, items), timeout=None))
            submitted = True
            async with self.turn_timeout_scope():
                while not prompt_task.done() or not self.driver._updates.empty():
                    if self.driver._protocol_failure is not None:
                        raise self.driver._protocol_failure
                    if self.driver._updates.empty():
                        wait_update = asyncio.create_task(self.driver._updates.get())
                        done, _ = await asyncio.wait({prompt_task, wait_update}, return_when=asyncio.FIRST_COMPLETED)
                        if wait_update not in done:
                            wait_update.cancel(); await asyncio.gather(wait_update, return_exceptions=True)
                            continue
                        message = wait_update.result()
                    else:
                        message = self.driver._updates.get_nowait()
                    if '_eof' in message:
                        raise message['_eof']
                    params = message.get('params', {})
                    if params.get('sessionId') != self.native_session_id:
                        continue
                    update = params.get('update', {})
                    tag = update.get('sessionUpdate')
                    content = update.get('content', {})
                    text = content.get('text', '') if isinstance(content, dict) else ''
                    if tag == 'agent_message_chunk':
                        self.output_seen = True
                        chunks.append(text)
                        await self.response_progress(text, ''.join(chunks), phase='assistant')
                    elif tag == 'agent_thought_chunk':
                        await self.progress(text, phase='thinking')
                    elif tag in {'tool_call', 'tool_call_update'}:
                        self.side_effects = self._tool_replay.observe(update)
                        if chunks:
                            segment = ''.join(chunks)
                            self.note_reply(segment, 'segment:' + str(len(segments)))
                            segments.append(segment); chunks.clear()
                            if segment.strip():
                                await emit(HarnessEvent('commentary', text=segment, data={
                                    'segment_id': f'{self.turn_id}:dsh:{len(segments)}', 'complete': True}))
                        await self.progress('', phase='tool', update=update)
                result = await prompt_task
                self.terminal = self.bridge.closing = True
                reason = result.get('stopReason')
                if reason in {'cancelled', 'canceled'}:
                    raise CortexError('interrupted', category='harness', uncertain=self.side_effects)
                if reason not in {'end_turn', 'endturn', 'completed', 'complete', 'stop'}:
                    code = classify_failure_code(reason)
                    raise CortexError(code if code == 'model_unavailable' else 'turn_failed',
                                      str(reason), category='harness', uncertain=self.side_effects)
                if self.pending - self.consumed:
                    # A missing observer signal is a real integration failure, not
                    # permission to call the original request consumed from an ACK.
                    raise CortexError('consumption_unconfirmed', category='harness', uncertain=True)
                if chunks:
                    self.note_reply(''.join(chunks), 'segment:' + str(len(segments)))
                text = ''.join(chunks) or (segments[-1] if segments else '')
                if self.stream_file_changes is not None:
                    self.stream_file_changes.finish()
                return self.result(text, self.native_session_id, patch=file_changes.patch() if file_changes is not None else '', source='DSH')
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            # ACP may have ended the turn without a receipt for something
            # already handed to a native hook. That is not safe to replay.
            self._uncertain_steer_ids = (
                self._unconfirmed_submitted_ids() if submitted else frozenset()
            )
            raise self.error(exc, submitted=submitted) from exc
        finally:
            self.bridge.closing = True
            if self.driver:
                self.driver.web_authorizer = None
            if wait_update is not None and not wait_update.done():
                wait_update.cancel()
                await asyncio.gather(wait_update, return_exceptions=True)
            if prompt_task and not prompt_task.done():
                if self.driver and self.driver.process and self.driver.process.returncode is None:
                    try:
                        await self.driver._send({'jsonrpc': '2.0', 'method': 'session/cancel', 'params': {'sessionId': self.native_session_id}})
                    except Exception:
                        pass
                prompt_task.cancel()
                await asyncio.gather(prompt_task, return_exceptions=True)
            if self.stream_file_changes is not None:
                self.stream_file_changes.clear()
                self.stream_file_changes = None

    def _unconfirmed_submitted_ids(self):
        not_injected = {key for prompt in self.bridge.pending for key in MARKER.findall(prompt)}
        return frozenset(self.pending - self.consumed - not_injected)

    def uncertain_steer_ids(self, turn_id):
        if turn_id != self.turn_id:
            return frozenset()
        if getattr(self, '_uncertain_steer_ids', None) is not None:
            return self._uncertain_steer_ids
        if not getattr(self, 'submitted', False) or self.terminal:
            return frozenset()
        return self._unconfirmed_submitted_ids()

    async def steer(self, turn_id, items):
        if turn_id != self.turn_id or self.bridge.closing or self.terminal or self.cancel_requested:
            raise CortexError('steer_rejected', category='harness')
        prev_deadline = self._turn_deadline
        self.extend_turn_deadline_for_items(items)
        try:
            items = await prepare_audio(self.session, items, self.transcriber, emit=self.emit)
        except BaseException:
            self._restore_turn_deadline(prev_deadline)
            raise
        if turn_id != self.turn_id or self.bridge.closing or self.terminal or self.cancel_requested:
            raise CortexError('steer_rejected', category='harness')
        self.extend_turn_deadline_for_items(items)
        self.add_inputs(items)
        task_mcp = self.driver is not None and any(
            server['name'] == 'cortex_task' for server in self.driver.mcp_servers)
        prefix = MCP_TASK_TOOL_PREFIX if task_mcp else 'cortex_task'
        has_images = any(part.kind == 'image' for item in items for part in item.parts)
        # A steered image travels through the task MCP: the hook channel only
        # carries text, so it is inspectable via input_images/view_image.
        self.bridge.pending.append(prompt_for(
            items, steer_notice_for(items, self.input_kinds),
            image_tools=bool(has_images and task_mcp), tool_prefix=prefix))

    async def interrupt(self, turn_id):
        preparing = await self.stop_preparation(turn_id)
        if preparing is not None:
            return preparing
        if turn_id != self.turn_id:
            raise CortexError('turn_mismatch', category='harness')
        self.cancel_requested = self.bridge.closing = True
        if self.driver and not self.terminal:
            await self.driver._send({'jsonrpc': '2.0', 'method': 'session/cancel', 'params': {'sessionId': self.native_session_id}})
        stopped = await settle(self.run_task, self.session.config.get('interrupt_timeout', 10))
        if not stopped:
            await self.close()
            return InterruptResult(None)
        return InterruptResult(frozenset(self.consumed)) if self.terminal else InterruptResult(None)

    async def close(self):
        driver, self.driver = self.driver, None
        self.native_session_id = None
        if driver:
            await driver.close()
        await self.bridge.close()


def _prepare_local(session):
    from dataclasses import replace
    settings = {**session.config, 'preferred_harness': 'dsh'}
    if executable := (settings.get('harnesses') or {}).get('dsh', {}).get('executable'):
        settings.setdefault('dsh_executable', executable)
    return replace(session, config=settings)


async def _fork_point(session, point, *, request_key, lease_values):
    from uuid import NAMESPACE_URL, uuid5
    from . import dsh_fork
    marker = ({'input_id': point.input_id} if point.input_id else
              {'turn_input_ids': point.input_ids, 'assistant_id': point.item_id,
               'assistant_text': point.text})
    return await dsh_fork.fork(session, marker, str(uuid5(NAMESPACE_URL, request_key)),
                               lease_values=lease_values)


ADAPTER = HarnessRegistration(DshHarness, prepare_local=_prepare_local, fork=_fork_point)
