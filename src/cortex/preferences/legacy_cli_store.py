"""Manage the old three-file profile preference format without changing hot cards."""
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path

from . import profiles
from .cold_ledger import (
    cold_path_for, empty_ledger, infer_premise_from_text, load_cold, rule_key, validate_cold,
)
from .provenance import audit_fields
from .storage import config_lock
from ..config_guard import check_file, config_lock as guarded_lock, require_service_user
from ..atomic_config import write_json
from ..files import atomic_write_text
from ..memory_domain import Address


def _read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _validate(hot):
    # Profiles already register channel IDs. A standalone store may belong to
    # another adapter: validate the shape, not a particular platform's ID grammar.
    return profiles.validate(hot, channel_validator=lambda value: profiles._string(value, 'channel ID'))


def _entries(hot):
    yield 'global', None, hot['global']
    for tag, data in hot['tags'].items():
        yield 'tag', tag, data['blocks']
    for channel, blocks in hot['channels'].items():
        yield 'channel', channel, blocks


def _scope(layer, target):
    return layer if target is None else f'{layer}:{target}'


def _index(hot):
    return {Address(_scope(layer, target), block['id']): (layer, target, block)
            for layer, target, blocks in _entries(hot) for block in blocks}


def _select_layer(hot, scope=None, layer=None, target=None):
    if scope is not None:
        from_scope, _, name = scope.partition(':')
        if layer and layer != from_scope or target and target != name:
            raise ValueError('--scope conflicts with --layer/--target')
        layer, target = from_scope, name or None
    layer = layer or 'global'
    if layer == 'global' and target is None:
        return layer, None
    if layer == 'tag' and target in hot['tags']:
        return layer, target
    if layer == 'channel':
        matches = [channel for channel, profile in hot['profiles'].items()
                   if target == channel or target in (profile['name'], *profile['aliases'])]
        if len(matches) == 1:
            return layer, matches[0]
    raise ValueError('choose a registered scope: global, tag:NAME or channel:ID (or --layer/--target)')


class LegacyStore:
    def __init__(self, path):
        self.path = path.resolve()
        self.cold_path = cold_path_for(self.path)
        self.log = self.path.with_name('preference-changelog.jsonl')
        self.backups = self.path.parent / 'dreaming-backups'
        self.pending = self.path.with_name('preference-cli-journal.json')

    def _read(self):
        hot = _validate(_read(self.path))
        cold = load_cold(self.path) if self.cold_path.exists() else empty_ledger(hot['revision'])
        raw = self.log.read_text(encoding='utf-8') if self.log.exists() else ''
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        return hot, cold, raw, rows

    def _finish(self, packet, hot, raw, rows):
        revision = packet['hot']['revision']
        if hot['revision'] not in (revision - 1, revision):
            raise ValueError('pending preference edit conflicts with a later legacy writer')
        if hot['revision'] == revision and hot != packet['hot']:
            raise ValueError('pending preference edit conflicts with another legacy writer at this revision')
        write_json(self.cold_path, packet['cold'])
        if hot['revision'] < revision:
            write_json(self.path, packet['hot'])
        row = packet['audit']
        if row not in rows:
            line = json.dumps(row, ensure_ascii=False)
            prefix = raw if not raw or raw.endswith('\n') else raw + '\n'
            atomic_write_text(self.log, prefix + line + '\n', mode=0o600)
        self.pending.unlink()

    def _read_locked(self, *, recover=False):
        if recover:
            # The guarded writer would reject this anyway. Do it before
            # preparing the journal or changing the cold counterpart.
            check_file(self.path, require_service_user(self.path.parent))
        hot, cold, raw, rows = self._read()
        if self.pending.exists():
            if not recover:
                raise ValueError('pending legacy preference edit; the next write will finish it before applying changes')
            self._finish(_read(self.pending), hot, raw, rows)
            hot, cold, raw, rows = self._read()
        return hot, cold, raw, rows

    def read(self):
        with config_lock(self.path), guarded_lock(self.path), guarded_lock(self.cold_path):
            return self._read_locked()

    def _backup(self, revision):
        exact = self.backups / f'rev-{revision}.json'
        cli = self.backups / f'rev-{revision:05d}-cli.json'
        candidates = [cli, exact, *sorted(self.backups.glob(f'rev-{revision:05d}-*.json'), reverse=True)]
        for path in candidates:
            if path.is_file():
                bundle = _read(path)
                if bundle.get('hot', {}).get('revision') != revision:
                    raise ValueError(f'backup does not contain revision {revision}')
                return _validate(bundle['hot']), validate_cold(bundle['cold'])
        raise ValueError(f'no legacy backup for revision {revision}')

    def change(self, args, provenance):
        with config_lock(self.path), guarded_lock(self.path), guarded_lock(self.cold_path):
            hot, cold, raw, rows = self._read_locked(recover=True)
            old_hot, old_cold = deepcopy(hot), deepcopy(cold)
            current = hot['revision']
            previous = None
            affected = []
            if args.action == 'rollback':
                if not 1 <= args.to < current:
                    raise ValueError('choose an earlier legacy revision')
                previous = self._backup(args.to)
            if previous and args.key is None:
                hot, cold = previous
                if any(hot[name] != old_hot[name] for name in ('team_id', 'owner_user_id')):
                    raise ValueError('legacy backup belongs to a different store')
                before, after = _index(old_hot), _index(hot)
                affected = sorted((key for key in before.keys() | after.keys() if before.get(key) != after.get(key)),
                                  key=lambda a: (a.scope, a.key))
            else:
                index = _index(hot)
                if args.scope or args.layer or args.target or args.action == 'set':
                    layer, target = _select_layer(hot, args.scope, args.layer, args.target)
                else:
                    matches = [value[:2] for a, value in index.items() if a.key == args.key]
                    if not matches and previous:
                        matches = [value[:2] for a, value in _index(previous[0]).items() if a.key == args.key]
                    if len(matches) != 1:
                        raise ValueError('entry missing or ambiguous; specify --scope')
                    layer, target = matches[0]
                address = Address(_scope(layer, target), args.key)
                affected = [address]
                blocks = profiles._target_blocks(hot, layer, target)
                key = rule_key(layer, target, args.key)
                former = index.get(address)
                card = cold['cards'].get(key, {})
                history = list(card.get('history', []))
                if former or card:
                    history.append({'revision': current, 'value': former[2] if former else None,
                                    'metadata': {k: v for k, v in card.items() if k != 'history'}})
                meta = {**card, 'scope': layer, 'target': target, 'id': args.key, 'history': history}
                if args.action == 'set':
                    if args.value_json is not None:
                        raise ValueError('legacy preferences require --text')
                    block = {'id': args.key, 'text': args.text, 'sources': [provenance['source_ref']]}
                    meta.update(provenance, updated_by=provenance['actor'], status='active', superseded_by=None,
                                why=provenance.get('why', ''), premise=infer_premise_from_text(args.text, provenance.get('why', '')))
                    history_sources = block['sources']
                elif previous:
                    prior_hot, prior_cold = previous
                    if any(prior_hot[name] != hot[name] for name in ('team_id', 'owner_user_id')):
                        raise ValueError('legacy backup belongs to a different store')
                    restored = _index(prior_hot).get(address)
                    if not former and not restored:
                        raise ValueError('entry absent in both current and target revision')
                    block = deepcopy(restored[2]) if restored else None
                    old_meta = prior_cold['cards'].get(key, {})
                    meta = {**old_meta, 'history': history, 'scope': layer, 'target': target,
                            'id': args.key, 'status': old_meta.get('status', 'active') if block else 'revoked'}
                    history_sources = block['sources'] if block else [provenance['source_ref']]
                else:
                    if not former:
                        raise ValueError('preference entry not found')
                    block = None
                    meta.update(provenance, updated_by=provenance['actor'], status='revoked')
                    history_sources = [provenance['source_ref']]
                if former:
                    position = blocks.index(former[2])
                    if block is None:
                        blocks.pop(position)
                    else:
                        blocks[position] = block
                elif block is not None:
                    blocks.append(block)
                cold['cards'][key] = meta
                # Existing prompt resolver expects only these two keys.
                hot.setdefault('rule_history', {})[key] = {'sources': history_sources, 'removed': block is None}

            hot['revision'] = cold['hot_revision'] = current + 1
            cold['updated_at'] = provenance['updated_at']
            _validate(hot)
            validate_cold(cold)
            row = {'action': args.action, 'revision': current + 1,
                   'addresses': [asdict(a) for a in affected], **provenance}
            if previous:
                row['to_revision'] = args.to
                row['whole_store'] = args.key is None
            self.backups.mkdir(mode=0o700, exist_ok=True)
            backup = self.backups / f'rev-{current:05d}-cli.json'
            if not backup.exists():
                write_json(backup, {'revision': current, 'hot': old_hot, 'cold': old_cold})
            packet = {'hot': hot, 'cold': cold, 'audit': row}
            write_json(self.pending, packet)
            self._finish(packet, old_hot, raw, rows)
            return row

    @staticmethod
    def entries(hot, cold, *, include_cold=False):
        index = _index(hot)
        for address, (layer, target, block) in index.items():
            yield address, block, cold['cards'].get(rule_key(layer, target, address.key), {})
        if include_cold:
            for card_key, card in cold['cards'].items():
                layer, target, key = json.loads(card_key)
                address = Address(_scope(layer, target), key)
                if address not in index:
                    yield address, {}, card
