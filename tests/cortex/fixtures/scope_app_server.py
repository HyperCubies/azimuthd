"""JSONL peer records exact native start/resume and context in an isolated test."""
import json
from pathlib import Path
import sys
import uuid

history = []
native = None
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    method, params = request.get('method'), request.get('params') or {}
    with Path('scope-wire.jsonl').open('a') as log:
        log.write(json.dumps({'method': method, 'params': params}) + '\n')
    result = {}
    turn = None
    if method in ('thread/start', 'thread/resume'):
        native = params.get('threadId') or 'scope-' + uuid.uuid4().hex
        result = {'thread': {'id': native}}
    elif method == 'thread/read':
        result = {'thread': {'id': native, 'turns': history}}
    elif method == 'turn/start':
        turn = 'turn-' + uuid.uuid4().hex
        result = {'turn': {'id': turn}}
    print(json.dumps({'id': request['id'], 'result': result}), flush=True)
    if turn:
        items = [{'type': 'userMessage', 'id': 'input-' + turn, 'clientId': params['clientUserMessageId']},
                 {'type': 'agentMessage', 'id': 'answer-' + turn, 'phase': 'final_answer', 'text': 'SCOPE_OK ' + native}]
        history.append({'id': turn, 'status': 'completed', 'items': items})
        print(json.dumps({'method': 'turn/completed', 'params': {'threadId': native, 'turnId': turn,
            'turn': {'id': turn, 'status': 'completed', 'items': items}}}), flush=True)
