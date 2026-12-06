"""Fixed message and receipt authority for a deployment-scoped producer."""
import re

OPERATIONS = frozenset({
    'POST /cortex/v1/send',
    'GET /cortex/v1/status/{delivery_id}',
    'POST /cortex/v1/retry/{delivery_id}',
})


def allows_http(method, path):
    return ((method == 'POST' and path == '/cortex/v1/send')
            or (method == 'GET' and re.fullmatch(r'/cortex/v1/status/[^/]+', path) is not None)
            or (method == 'POST' and re.fullmatch(r'/cortex/v1/retry/[^/]+', path) is not None))


def allows_send(body, *, slack_channel, qq_group):
    target = body.target
    if (not target or body.replace_message_id is not None or body.reply_to_message_id is not None
            or body.model is not None or body.harness is not None
            or body.source_label or body.qq_forward or body.qq_forward_meta is not None
            or not all(part.kind in {'text', 'markdown'} and not (part.path or part.files or part.source)
                       for part in body.parts)):
        return False
    if (target.platform, target.channel) == ('slack', slack_channel):
        if body.destination == 'new_thread':
            return body.mode == 'display' and target.thread is None
        return bool(not body.title and target.thread and re.fullmatch(r'[0-9]+\.[0-9]{6}', target.thread))
    return ((target.platform, target.channel) == ('qq', qq_group) and target.thread is None
            and body.mode == 'display' and body.destination == 'existing' and not body.title)
