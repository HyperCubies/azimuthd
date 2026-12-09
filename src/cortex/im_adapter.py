"""Narrow IM extension seam. Authentication and native API calls stay outside Core."""
from __future__ import annotations

from typing import Protocol

from .archive import Archive, ArchiveEvent
from .contracts import Checkpoint, Part, Target


class ManagedTransport(Protocol):
    async def send_managed(self, target: Target, part: Part, key: str, receipt: dict,
                           checkpoint: Checkpoint, authorize_commit) -> dict:
        """Recheck immediately before every native write, after any preparation.

        Checkpoint the native receipt before readback. A committed write whose
        readback is pending uses inspect; inspect never writes or needs a grant.
        """
        ...

    async def inspect(self, target: Target, part: Part, key: str, receipt: dict) -> dict | None: ...


class Inbound:
    """Custody first, then optionally route an authenticated message to Inbox."""
    def __init__(self, messages, *, archive_for, should_reply):
        self.messages = messages
        self.archive_for = archive_for
        self.should_reply = should_reply

    def _archive(self, target) -> Archive:
        return self.archive_for(Target(target.platform, target.channel))

    def archive_only(self, target, event: ArchiveEvent):
        """Late updates or media preparation never create a user turn."""
        self._archive(target).append(event)

    async def receive(self, target, event: ArchiveEvent, *, actor, admission, parts=(), references=(),
                      author_input=None):
        self.archive_only(target, event)
        if event.kind != 'message_new' or not self.should_reply(target, event, admission):
            return None
        return await self.messages.accept(platform=target.platform, channel=target.channel,
                                          thread=target.thread, source_key=event.event_key,
                                          text=event.body, actor=actor, parts=parts, references=references,
                                          source_context=admission,
                                          **({'author_input': author_input} if author_input is not None else {}))
