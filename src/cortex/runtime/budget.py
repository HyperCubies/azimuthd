"""Reuse the existing shared QQ/Slack execution resource domain."""
from __future__ import annotations

import asyncio
import importlib


class CapacityWait(RuntimeError):
    def __init__(self, decision):
        super().__init__('shared execution capacity temporarily unavailable')
        self.decision = decision


class ProcessBudget:
    """Explicit unwrapped execution for isolated tests / disabled host policy."""
    enabled = False
    detached = False

    async def prepare(self, token, argv, cwd, env, *, detached=False, emergency=False):
        return argv

    async def started(self, token):
        pass

    async def failed(self, token):
        pass

    async def close(self, token):
        pass

    async def unit_status(self, token):
        return {}

    async def unit_diagnostics(self, token):
        return {}


class SharedBudget:
    """Delegates admission, cgroup launch and memory growth to the common code.

    Enabled-policy failures propagate; there is no implicit unbounded fallback.
    Only this pool's own transient unit tokens are ever passed to stop_unit.
    """
    def __init__(self, policy=None, *, module=None, detached=True):
        self.module = module or importlib.import_module('cortex.runtime.budget_domain')
        self.policy = policy if policy is not None else self.module.policy()
        self.enabled = self.policy['enabled']
        self.detached = bool(detached and self.enabled and hasattr(self.module, 'unit_status'))

    async def prepare(self, token, argv, cwd, env, *, detached=None, emergency=False):
        if not self.enabled:
            return argv
        use_detached = self.detached if detached is None else (detached and hasattr(self.module, 'unit_status'))
        details = {}
        kwargs = {'diagnostics': details}
        if emergency:
            kwargs['emergency'] = True
        admitted = await asyncio.to_thread(self.module.reserve_start, self.policy, token, **kwargs)
        if not admitted:
            raise CapacityWait(details)
        try:
            if use_detached:
                return await asyncio.to_thread(self.module.launch_command, self.policy, token, argv, cwd, env, detached=True)
            return await asyncio.to_thread(self.module.launch_command, self.policy, token, argv, cwd, env)
        except BaseException:
            await asyncio.to_thread(self.module.release_start, self.policy, token)
            raise

    async def unit_status(self, token):
        if self.enabled and hasattr(self.module, 'unit_status'):
            return await asyncio.to_thread(self.module.unit_status, self.policy, token)
        return {}

    async def unit_diagnostics(self, token):
        if self.enabled and hasattr(self.module, 'unit_diagnostics'):
            return await asyncio.to_thread(self.module.unit_diagnostics, self.policy, token)
        return {}

    async def apply_session_floor(self, token, target_bytes):
        if not self.enabled or not hasattr(self.module, 'request_memory'):
            return None
        from pathlib import Path
        group = Path(self.policy['cgroup_path']) / self.module._unit(token)
        return await asyncio.to_thread(
            self.module.request_memory, self.policy, target_bytes, source='explicit', group=group, at_least=True)

    async def started(self, token):
        if self.enabled:
            await asyncio.to_thread(self.module.release_start, self.policy, token)

    async def failed(self, token):
        if self.enabled:
            await asyncio.to_thread(self.module.stop_unit, self.policy, token)

    async def close(self, token):
        if self.enabled:
            await asyncio.to_thread(self.module.stop_unit, self.policy, token)

    async def request_memory(self, target_bytes):
        # Called inside the worker's execution cgroup. The existing common
        # mechanism validates that identity and changes its actual memory.max.
        return await asyncio.to_thread(self.module.request_memory, self.policy, target_bytes)

    async def status(self):
        return await asyncio.to_thread(self.module.memory_budget_status, self.policy)
