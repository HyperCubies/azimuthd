"""Automated cross-layer Preference Dreaming (Hot/Cold synthesis & upward abstraction).

Consumes buffered implicit `preference_materials` and fragmented channel/tag blocks,
performing four deterministic-validated operations without manual approval gates:
  1. `covered_by_existing` — 0 hot-card growth; appends new fact quotes/reasons to Cold Card
  2. `promote_upward` — refines/creates `global` or `tag` generative principle & subsumes channel patches
  3. `consolidate_layer` — merges fragmented blocks within one channel/tag into generative principles
  4. `retire_completed` — removes finished one-off tasks from Hot Snapshot into Cold Card history


Hot revisions publish a diff and one-command rollback in the daily `#learning-feed` thread.
"""
from __future__ import annotations

import sys as _entry_sys
from pathlib import Path as _EntryPath
if __name__ == '__main__' and not __package__:
    _entry_sys.path.insert(0, str(_EntryPath(__file__).resolve().parents[2]))
    from cortex.runtime.cli_entry import run
    run('cortex.learning.preference_dreaming')

import argparse
from contextlib import closing
import copy
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

from cortex.preferences import cold_ledger, notify, profiles, project_boundary

ROOT = notify.LEGACY_FEED.parent
FRAGMENT_BLOCK_THRESHOLD = 3


def _is_layer_fragmented(blks: list[dict[str, Any]], threshold: int = FRAGMENT_BLOCK_THRESHOLD) -> bool:
    learned_count = sum(1 for b in blks if b['id'].startswith('learned-'))
    has_dup_prefix = any(b['id'].startswith('learned-learned-') for b in blks)
    return len(blks) > max(threshold, 4) or learned_count >= 2 or has_dup_prefix


def find_fragmented_layers(hot: dict[str, Any], threshold: int = FRAGMENT_BLOCK_THRESHOLD) -> list[dict[str, Any]]:
    fragmented: list[dict[str, Any]] = []
    for tag, spec in sorted(hot.get('tags', {}).items()):
        blks = spec.get('blocks', [])
        if _is_layer_fragmented(blks, threshold):
            fragmented.append({
                'scope': 'tag',
                'target': tag,
                'label': f'tag:{tag}',
                'block_count': len(blks),
                'chars': sum(len(b['text']) for b in blks),
                'blocks': blks,
            })
    profiles_map = hot.get('profiles', {})
    for cid, blks in sorted(hot.get('channels', {}).items()):
        if _is_layer_fragmented(blks, threshold):
            rec = profiles_map.get(cid, {})
            fragmented.append({
                'scope': 'channel',
                'target': cid,
                'label': f"channel:{rec.get('name', cid)}({cid})",
                'inherit_global': rec.get('inherit_global', True),
                'tags': rec.get('tags', []),
                'block_count': len(blks),
                'chars': sum(len(b['text']) for b in blks),
                'blocks': blks,
            })
    return fragmented


def _materials_db(path: Path, *, readonly=True):
    # preference_materials is native SQLite text, not the retiring content store.
    mode = 'ro' if readonly else 'rw'
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=' + mode, uri=True)
    db.row_factory = sqlite3.Row
    return db


def load_pending_materials(learning_root: Path = ROOT, limit: int = 60) -> list[dict[str, Any]]:
    db_path = Path(learning_root) / 'state.sqlite3'
    if not db_path.exists():
        return []
    with closing(_materials_db(db_path)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'preference_materials' not in tables:
            return []
        rows = db.execute(
            "SELECT * FROM preference_materials WHERE status='pending' ORDER BY created ASC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['sources'] = json.loads(d['sources'] or '[]')
        d['quotes'] = json.loads(d['quotes'] or '[]')
        out.append(d)
    return out


DREAM_OPERATION_KINDS = ("covered_by_existing", "promote_upward", "consolidate_layer", "retire_completed")
DREAM_SCOPES = ("global", "tag", "channel")
DREAM_TEXT_REQUIRED = ("promote_upward", "consolidate_layer")


def dream_plan_fields() -> dict[str, Any]:
    """Describe the existing validator and writer inputs without dumping source."""
    return {
        "required": {"operations": "list"},
        "optional": {"overview": "string"},
        "operation": {
            "kind": DREAM_OPERATION_KINDS, "scope": DREAM_SCOPES,
            "target": "existing channel/tag id; omitted for global",
            "block_id": "[a-z][a-z0-9-]{1,100}",
            "hot_text_required_for": DREAM_TEXT_REQUIRED,
            "optional": {"material_ids": "pending material IDs",
                         "subsumed_blocks": [{"scope": "scope", "target": "scope target", "id": "block ID"}],
                         "why": "cold-card rationale", "premise": {"kind": "stable or provisional"}},
        },
        "validation": "pref-dream run --dry-run --plan-file PATH (also checks source, targets and protected blocks)",
    }


def validate_dream_plan(plan: dict[str, Any], hot: dict[str, Any], pending_ids: set[str]) -> dict[str, Any]:
    if not isinstance(plan, dict) or not isinstance(plan.get('operations'), list):
        raise ValueError('invalid dream plan structure')
    if not isinstance(plan.get('overview', ''), str):
        raise ValueError('invalid dream plan overview')
    for op in plan['operations']:
        kind = op.get('kind')
        if kind not in DREAM_OPERATION_KINDS:
            raise ValueError(f'unsupported dream operation kind: {kind}')
        scope = op.get('scope')
        target = op.get('target') if scope != 'global' else None
        bid = str(op.get('block_id') or '').strip()
        if scope not in DREAM_SCOPES or not re.fullmatch(r'[a-z][a-z0-9-]{1,100}', bid):
            raise ValueError(f'invalid dream target/block_id: {scope}:{target}:{bid}')
        if scope == 'global' and bid == 'policy-pack-selection' and kind != 'covered_by_existing':
            raise ValueError('policy-pack-selection is managed explicitly and cannot be mutated by automated dreaming')
        if scope == 'tag' and target not in hot['tags'] and target not in profiles.INTRINSIC_TAGS:
            raise ValueError(f'unknown dream tag target: {target}')
        if scope == 'channel' and target not in hot['profiles']:
            raise ValueError(f'unknown dream channel target: {target}')
        if kind in DREAM_TEXT_REQUIRED:
            if not isinstance(op.get('hot_text'), str) or not op['hot_text'].strip():
                raise ValueError(f'{kind} requires non-empty hot_text on {bid}')
        if kind == 'covered_by_existing':
            existing_ids = {b['id'] for b in profiles._target_blocks(copy.deepcopy(hot), scope, target)}
            if bid not in existing_ids:
                raise ValueError(f'covered_by_existing references missing block {scope}:{target}:{bid}')
        for mid in op.get('material_ids') or []:
            if mid not in pending_ids:
                raise ValueError(f'dream operation cites unknown material_id: {mid}')
        for sub in op.get('subsumed_blocks') or []:
            s_scope = sub.get('scope')
            s_target = sub.get('target') if s_scope != 'global' else None
            s_id = sub.get('id')
            if s_scope not in DREAM_SCOPES or not s_id:
                raise ValueError(f'invalid subsumed_blocks entry: {sub}')
            if s_scope == 'global' and s_id == 'policy-pack-selection':
                raise ValueError('policy-pack-selection cannot be subsumed by automated dreaming')
            if s_scope == 'channel' and hot['profiles'].get(s_target, {}).get('inherit_global') is False and scope == 'global':
                raise ValueError(f'cannot subsume isolated channel {s_target} rule into global')
    return plan


def apply_dream_plan(
    pref_path: str | Path,
    plan: dict[str, Any],
    *,
    learning_root: Path = ROOT,
    backup_dir: Path = cold_ledger.DEFAULT_BACKUP_DIR,
    cfg: dict[str, Any] | None = None,
    source_tag: str = '',
    dry_run: bool = False,
) -> dict[str, Any]:
    pref_path = Path(pref_path)
    hot_before = profiles.load(pref_path, cfg)
    if 'expected_revision' in plan and plan['expected_revision'] != hot_before['revision']:
        raise ValueError('preferences revision changed since the plan was prepared')
    cold_before = cold_ledger.load_cold(pref_path)
    materials = load_pending_materials(learning_root, limit=200)
    mat_by_id = {m['id']: m for m in materials}
    validate_dream_plan(plan, hot_before, set(mat_by_id))

    ops = []
    blocked = []
    for op in plan['operations']:
        reasons = (project_boundary.project_detail_reasons(op['hot_text'])
                   if op['kind'] in ('promote_upward', 'consolidate_layer') else [])
        if reasons:
            blocked.append({k: op.get(k) for k in ('kind', 'scope', 'target', 'block_id')} | {'reasons': reasons})
        else:
            ops.append(op)
    boundary_report = {'blocked_project_operations': blocked, 'project_drift': project_boundary.scan_hot(hot_before)}
    overview = ('已拦下含项目细节的操作；归并结果仅计其余合格操作。' if blocked else plan.get('overview', ''))
    if not ops:
        return {
            **boundary_report,
            'ok': True,
            'changed': False,
            'before_revision': hot_before['revision'],
            'after_revision': hot_before['revision'],
            'overview': overview or '无待归并材料或碎片块。',
            'counts': {'covered_by_existing': 0, 'promote_upward': 0, 'consolidate_layer': 0, 'retire_completed': 0},
        }

    now = time.time()
    ref_marker = source_tag or f"preference-dream:{now:.6f}"

    def _mutate_hot(data: dict[str, Any]) -> None:
        prior = copy.deepcopy(data)
        history = data.setdefault('rule_history', {})
        for op in ops:
            kind = op['kind']
            scope = op['scope']
            target = op.get('target') if scope != 'global' else None
            bid = op['block_id'].strip()

            if kind == 'covered_by_existing':
                continue

            if kind == 'retire_completed':
                t_blocks = profiles._target_blocks(data, scope, target)
                old_b = next((b for b in t_blocks if b['id'] == bid), None)
                if old_b is not None:
                    t_blocks[:] = [b for b in t_blocks if b['id'] != bid]
                    hk = cold_ledger.rule_key(scope, target, bid)
                    history[hk] = {'sources': list(dict.fromkeys([*old_b['sources'], ref_marker])), 'removed': True}
                for sub in op.get('subsumed_blocks') or []:
                    s_scope = sub['scope']
                    s_target = sub.get('target') if s_scope != 'global' else None
                    s_blocks = profiles._target_blocks(data, s_scope, s_target)
                    sb = next((b for b in s_blocks if b['id'] == sub['id']), None)
                    if sb is not None:
                        s_blocks[:] = [b for b in s_blocks if b['id'] != sub['id']]
                        hk = cold_ledger.rule_key(s_scope, s_target, sub['id'])
                        history[hk] = {'sources': list(dict.fromkeys([*sb['sources'], ref_marker])), 'removed': True}
                continue

            # promote_upward or consolidate_layer
            donor_sources: list[str] = []
            cur_blocks_prior = profiles._target_blocks(prior, scope, target)
            cur_existing = next((b for b in cur_blocks_prior if b['id'] == bid), None)
            if cur_existing:
                donor_sources.extend(cur_existing['sources'])
            for mid in op.get('material_ids') or []:
                donor_sources.extend(mat_by_id[mid]['sources'])
            for sub in op.get('subsumed_blocks') or []:
                s_scope = sub['scope']
                s_target = sub.get('target') if s_scope != 'global' else None
                s_prior = profiles._target_blocks(prior, s_scope, s_target)
                sb = next((b for b in s_prior if b['id'] == sub['id']), None)
                if sb is not None:
                    donor_sources.extend(sb['sources'])
            lineage = list(dict.fromkeys([*donor_sources, ref_marker]))

            dest_blocks = profiles._target_blocks(data, scope, target)
            dest_old = next((b for b in dest_blocks if b['id'] == bid), None)
            new_blk = {'id': bid, 'text': op['hot_text'].strip(), 'sources': lineage}
            if dest_old is None:
                dest_blocks.append(new_blk)
            else:
                dest_blocks[dest_blocks.index(dest_old)] = new_blk
            history[cold_ledger.rule_key(scope, target, bid)] = {'sources': lineage, 'removed': False}

            for sub in op.get('subsumed_blocks') or []:
                s_scope = sub['scope']
                s_target = sub.get('target') if s_scope != 'global' else None
                if s_scope == scope and s_target == target and sub['id'] == bid:
                    continue
                s_blocks = profiles._target_blocks(data, s_scope, s_target)
                sb = next((b for b in s_blocks if b['id'] == sub['id']), None)
                if sb is not None:
                    s_blocks[:] = [b for b in s_blocks if b['id'] != sub['id']]
                    hk = cold_ledger.rule_key(s_scope, s_target, sub['id'])
                    history[hk] = {'sources': list(dict.fromkeys([*sb['sources'], ref_marker])), 'removed': True}

    def _char_total(d: dict[str, Any]) -> int:
        return (
            sum(len(b['text']) for b in d.get('global', []))
            + sum(len(b['text']) for t in d.get('tags', {}).values() for b in t.get('blocks', []))
            + sum(len(b['text']) for blks in d.get('channels', {}).values() for b in blks)
        )

    def _block_total(d: dict[str, Any]) -> int:
        return (
            len(d.get('global', []))
            + sum(len(t.get('blocks', [])) for t in d.get('tags', {}).values())
            + sum(len(blks) for blks in d.get('channels', {}).values())
        )

    sim_hot = copy.deepcopy(hot_before)
    _mutate_hot(sim_hot)
    hot_changed = sim_hot != hot_before
    if hot_changed:
        sim_hot['revision'] += 1
        profiles.validate(sim_hot)
        for ch_id, rec in sim_hot['profiles'].items():
            profiles._compose(sim_hot, ch_id, rec)

    counts = {'covered_by_existing': 0, 'promote_upward': 0, 'consolidate_layer': 0, 'retire_completed': 0}
    for op in ops:
        counts[op['kind']] = counts.get(op['kind'], 0) + 1

    if dry_run:
        return {
            **boundary_report,
            'ok': True,
            'dry_run': True,
            'changed': hot_changed or bool(ops),
            'before_revision': hot_before['revision'],
            'after_revision': sim_hot['revision'],
            'before_blocks': _block_total(hot_before),
            'after_blocks': _block_total(sim_hot),
            'before_chars': _char_total(hot_before),
            'after_chars': _char_total(sim_hot),
            'overview': overview,
            'counts': counts,
            'operations': ops,
        }

    backup_path = cold_ledger.save_dreaming_backup(pref_path, backup_dir=backup_dir, label='pre-dream')
    if hot_changed:
        actual_hot = profiles.update(pref_path, _mutate_hot, cfg=cfg, expected_revision=hot_before['revision'], notify=False)
    else:
        actual_hot = hot_before
    new_rev = actual_hot['revision']

    def _mutate_cold(cold: dict[str, Any]) -> None:
        cold['hot_revision'] = new_rev
        cards = cold.setdefault('cards', {})
        for op in ops:
            kind = op['kind']
            scope = op['scope']
            target = op.get('target') if scope != 'global' else None
            bid = op['block_id'].strip()
            rk = cold_ledger.rule_key(scope, target, bid)

            mat_facts = []
            for mid in op.get('material_ids') or []:
                m = mat_by_id[mid]
                q_map: dict[str, list[str]] = {}
                for q in m.get('quotes') or []:
                    if isinstance(q, dict) and q.get('source') and q.get('quote'):
                        q_map.setdefault(q['source'], []).append(q['quote'])
                for src in m.get('sources') or []:
                    for qt in (q_map.get(src) or ['']):
                        mat_facts.append({
                            'ref': src,
                            'quote': qt,
                            'reason': m.get('reason', ''),
                            'job_id': m.get('job_id', ''),
                            'rev': new_rev,
                            'at': now,
                        })

            sub_keys: list[str] = []
            sub_facts: list[dict[str, Any]] = []
            for sub in op.get('subsumed_blocks') or []:
                s_scope = sub['scope']
                s_target = sub.get('target') if s_scope != 'global' else None
                sk = cold_ledger.rule_key(s_scope, s_target, sub['id'])
                if sk != rk:
                    sub_keys.append(sk)
                old_sub_card = cards.get(sk)
                s_hot_blocks = profiles._target_blocks(copy.deepcopy(hot_before), s_scope, s_target)
                s_hot_blk = next((b for b in s_hot_blocks if b['id'] == sub['id']), None)
                if old_sub_card:
                    sub_facts.extend(old_sub_card.get('facts', []))
                elif s_hot_blk:
                    for src in s_hot_blk.get('sources', []):
                        sub_facts.append({'ref': src, 'quote': '', 'reason': f"原规则 {sub['id']} 继承来源", 'job_id': '', 'rev': hot_before['revision'], 'at': now})
                if sk != rk:
                    tomb = old_sub_card or {
                        'scope': s_scope,
                        'target': s_target,
                        'id': sub['id'],
                        'why': (f"原正文：{s_hot_blk['text']}" if s_hot_blk else ''),
                        'premise': {'kind': 'stable', 'summary': '已被上位/同层抽象吸收', 'revisit_when': ''},
                        'subsumed_rules': [],
                        'facts': (
                            [{'ref': src, 'quote': '', 'reason': '', 'job_id': '', 'rev': hot_before['revision'], 'at': now} for src in s_hot_blk.get('sources', [])]
                            if s_hot_blk else []
                        ),
                    }
                    tomb['status'] = 'retired_completed' if kind == 'retire_completed' else 'subsumed'
                    tomb['superseded_by'] = None if kind == 'retire_completed' else rk
                    tomb['updated_at'] = now
                    cards[sk] = tomb

            card = cards.get(rk) or {
                'scope': scope,
                'target': target,
                'id': bid,
                'status': 'active',
                'superseded_by': None,
                'why': '',
                'premise': {'kind': 'stable', 'summary': '', 'revisit_when': ''},
                'subsumed_rules': [],
                'facts': [],
                'updated_at': now,
            }
            if kind == 'retire_completed':
                card['status'] = 'retired_completed'
                if op.get('why'):
                    card['why'] = f"{card.get('why', '').strip()}\n[结项退役 rev={new_rev}] {op['why'].strip()}".strip()
            else:
                card['status'] = 'active'
                card['superseded_by'] = None
                if op.get('why'):
                    card['why'] = op['why'].strip()
                if isinstance(op.get('premise'), dict) and op['premise'].get('kind') in ('stable', 'provisional'):
                    card['premise'] = {
                        'kind': op['premise']['kind'],
                        'summary': str(op['premise'].get('summary', '')),
                        'revisit_when': str(op['premise'].get('revisit_when', '')),
                    }
                elif kind in DREAM_TEXT_REQUIRED:
                    card['premise'] = cold_ledger.infer_premise_from_text(op.get('hot_text', ''), op.get('why', ''))
            card['subsumed_rules'] = list(dict.fromkeys([*card.get('subsumed_rules', []), *sub_keys]))
            card['facts'] = cold_ledger._merge_facts(card.get('facts', []), [*mat_facts, *sub_facts])
            card['updated_at'] = now
            cards[rk] = card

    cold_ledger.update_cold(pref_path, _mutate_cold)

    consumed_mids = [mid for op in ops for mid in (op.get('material_ids') or [])]
    if consumed_mids:
        db_path = Path(learning_root) / 'state.sqlite3'
        if db_path.exists():
            with closing(_materials_db(db_path, readonly=False)) as db:
                marks = ','.join('?' for _ in consumed_mids)
                db.execute(
                    f"UPDATE preference_materials SET status='dreamed', dreamed_revision=?, resolution=?, updated=? WHERE id IN ({marks})",
                    (new_rev, overview[:300], now, *consumed_mids),
                )
                db.commit()

    notify.committed_change(pref_path, hot_before, actual_hot)

    return {
        **boundary_report,
        'ok': True,
        'changed': True,
        'before_revision': hot_before['revision'],
        'after_revision': new_rev,
        'before_blocks': _block_total(hot_before),
        'after_blocks': _block_total(actual_hot),
        'before_chars': _char_total(hot_before),
        'after_chars': _char_total(actual_hot),
        'materials_consumed': len(set(consumed_mids)),
        'backup_file': str(backup_path),
        'overview': overview,
        'counts': counts,
        'operations': ops,
    }


def render_dreaming_thread_card(day: str, report: dict[str, Any]) -> str:
    b_rev, a_rev = report['before_revision'], report['after_revision']
    b_chars, a_chars = report.get('before_chars', 0), report.get('after_chars', 0)
    delta_chars = a_chars - b_chars
    b_blks, a_blks = report.get('before_blocks', 0), report.get('after_blocks', 0)
    counts = report.get('counts', {})

    lines = [
        f"**{day} · Preference Dreaming 自动抽象与冷热归并（`rev {b_rev} → {a_rev}`）**",
        '',
        report.get('overview') or '已完成日常材料与频道碎片的跨层抽象归并。',
        '',
        (
            f"- **体量账本**：活跃热卡块 `{b_blks} → {a_blks}`（`{a_blks - b_blks:+d}`），"
            f"热卡总字数 `{b_chars:,} → {a_chars:,}`（`{delta_chars:+,}` 字），"
            f"消化缓冲材料 `{report.get('materials_consumed', 0)}` 条"
        ),
        (
            f"- **动作分布**：跨层上浮 `{counts.get('promote_upward', 0)}` 项 · "
            f"同层合并 `{counts.get('consolidate_layer', 0)}` 项 · "
            f"既有覆盖仅挂冷卡 `{counts.get('covered_by_existing', 0)}` 项 · "
            f"完结退池 `{counts.get('retire_completed', 0)}` 项"
        ),
    ]
    if blocked_count := len(report.get('blocked_project_operations', [])):
        lines.append(f'- **项目细节拦截**：{blocked_count} 项未执行，未据此消费关联材料。')

    for op in report.get('operations', [])[:12]:
        kind = op['kind']
        target_str = 'global' if op['scope'] == 'global' else f"{op['scope']}:{op.get('target')}"
        sub_n = len(op.get('subsumed_blocks') or [])
        if kind == 'promote_upward':
            lines.append(f"\n- **[跨层上浮]** `{target_str} / {op['block_id']}`（吸收下位块 `{sub_n}` 条）\n  动因：{op.get('why', '')[:180]}")
        elif kind == 'consolidate_layer':
            lines.append(f"\n- **[同层抽象]** `{target_str} / {op['block_id']}`（归并 `{sub_n}` 条）\n  动因：{op.get('why', '')[:180]}")
        elif kind == 'retire_completed':
            lines.append(f"\n- **[结项归档]** `{target_str} / {op['block_id']}` → 移入冷卡历史\n  原因：{op.get('why', '')[:160]}")
        elif kind == 'covered_by_existing':
            lines.append(f"\n- **[冷卡补证·热卡0增长]** `{target_str} / {op['block_id']}`（新增事实引用 `{len(op.get('material_ids') or [])}` 条）")

    lines.append(
        f"\n\n回查冷卡动因与原话：`pref-why <关键词或规则ID>`；"
        f"一键原子回滚：`pref-dream rollback --to-revision {b_rev}`（或直接在本线程回复调整）。"
    )
    return '\n'.join(lines)


def run_dreaming_once(
    cfg: dict[str, Any],
    *,
    learning_root: Path = ROOT,
    backup_dir: Path = cold_ledger.DEFAULT_BACKUP_DIR,
    plan: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    pref_path = Path(cfg['profile_preferences_file'])
    if plan is None:
        raise ValueError('请在 #dreaming 线程生成计划，或用 pref-dream run --plan-file <计划.json> 执行。')
    return apply_dream_plan(
        pref_path,
        plan,
        learning_root=learning_root,
        backup_dir=backup_dir,
        cfg=cfg,
        dry_run=dry_run,
    )


def status(pref_path: Path = cold_ledger.DEFAULT_PREFS_PATH, learning_root: Path = ROOT, backup_dir: Path = cold_ledger.DEFAULT_BACKUP_DIR) -> dict[str, Any]:
    hot = profiles.load(pref_path)
    cold = cold_ledger.load_cold(pref_path)
    materials = load_pending_materials(learning_root, limit=500)
    fragmented = find_fragmented_layers(hot)
    backups = sorted(Path(backup_dir).glob('rev-*.json'), reverse=True) if Path(backup_dir).exists() else []
    by_status: dict[str, int] = {}
    provisional_count = 0
    for card in cold.get('cards', {}).values():
        st = card.get('status', 'active')
        by_status[st] = by_status.get(st, 0) + 1
        if st == 'active' and (card.get('premise') or {}).get('kind') == 'provisional':
            provisional_count += 1
    return {
        'ok': True,
        'hot_revision': hot['revision'],
        'cold_hot_revision': cold.get('hot_revision', 0),
        'active_blocks': (
            len(hot.get('global', []))
            + sum(len(t.get('blocks', [])) for t in hot.get('tags', {}).values())
            + sum(len(b) for b in hot.get('channels', {}).values())
        ),
        'active_chars': (
            sum(len(b['text']) for b in hot.get('global', []))
            + sum(len(b['text']) for t in hot.get('tags', {}).values() for b in t.get('blocks', []))
            + sum(len(b['text']) for blks in hot.get('channels', {}).values() for b in blks)
        ),
        'cold_cards_by_status': by_status,
        'active_provisional_rules': provisional_count,
        'pending_materials': len(materials),
        'fragmented_layers': [{'label': f['label'], 'blocks': f['block_count'], 'chars': f['chars']} for f in fragmented],
        'available_backups': [p.name for p in backups[:10]],
        'project_drift': project_boundary.scan_hot(hot),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Manage Cortex Preference Dreaming, pending materials, and atomic rollbacks.')
    parser.add_argument('--file', type=Path, default=cold_ledger.DEFAULT_PREFS_PATH)
    parser.add_argument('--learning-root', type=Path, default=ROOT)
    parser.add_argument('--backup-dir', type=Path, default=cold_ledger.DEFAULT_BACKUP_DIR)
    sub = parser.add_subparsers(dest='command', required=True)

    sub.add_parser('status', help='Show Hot/Cold ledger state, pending materials, project drift, and backups')

    p_mat = sub.add_parser('materials', help='List buffered implicit preference materials')
    p_mat.add_argument('--status', default='pending', choices=('pending', 'dreamed', 'all'))
    p_mat.add_argument('--limit', type=int, default=20)

    p_run = sub.add_parser('run', help='Execute a plan prepared in #dreaming',
                           description='Prepare a plan in #dreaming, then pass it using --plan-file.')
    p_run.add_argument('--dry-run', action='store_true')
    p_run.add_argument('--plan-file', type=Path, help='Pre-built Dreaming plan JSON file from #dreaming')
    p_run.add_argument('--post-to-feed', action='store_true', help='Compatibility option: revision diffs are already published automatically')

    p_rb = sub.add_parser('rollback', help='Atomically restore Hot + Cold preference ledgers to a saved revision')
    p_rb.add_argument('--to-revision', type=int, required=True)

    args = parser.parse_args(argv)
    if args.command == 'run' and not args.plan_file:
        p_run.error('请在 #dreaming 线程生成计划，再用 --plan-file <计划.json> 执行。')
    if args.command == 'status':
        print(json.dumps(status(args.file, args.learning_root, args.backup_dir), ensure_ascii=False, indent=2))
        return 0

    if args.command == 'materials':
        db_path = args.learning_root / 'state.sqlite3'
        if not db_path.exists():
            print('[]')
            return 0
        with closing(_materials_db(db_path)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'preference_materials' not in tables:
                print('[]')
                return 0
            if args.status == 'all':
                rows = db.execute('SELECT * FROM preference_materials ORDER BY created DESC LIMIT ?', (args.limit,)).fetchall()
            else:
                rows = db.execute('SELECT * FROM preference_materials WHERE status=? ORDER BY created DESC LIMIT ?', (args.status, args.limit)).fetchall()
        print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
        return 0

    identity = profiles.load(args.file)
    cfg = {key: identity[key] for key in ('team_id', 'owner_user_id')}
    cfg['profile_preferences_file'] = str(args.file)

    if args.command == 'rollback':
        res = cold_ledger.rollback_to_revision(args.file, args.to_revision, backup_dir=args.backup_dir, cfg=cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == 'run':
        report = run_dreaming_once(
            cfg,
            plan=json.loads(args.plan_file.read_text(encoding='utf-8')),
            learning_root=args.learning_root,
            backup_dir=args.backup_dir,
            dry_run=args.dry_run,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
