"""Index and read existing evidence; no secondary copy of conversation bodies."""
from __future__ import annotations

from contextlib import closing
import json

from .session_deltas import CORE_DB, _owner, _persistent_input, _private, _read_only, _SESSION_FIELDS


def preference_ids(obs):
    for session in obs["owner_deltas"]["sessions"]:
        for item in session["owner_input_ids"]:
            yield item, session


def _reply(db, row):
    # Final deliveries are explicit, not arbitrary messages emitted by the turn.
    # compat-final binds an input; turn binds the whole box (including steers).
    exact = ("compat-final:" + row["item_id"], "control:" + row["item_id"])
    turn = row["turn_id"]
    effective = json.loads(row["turn_target"] or row["session_target"])
    rows = db.execute(
        """SELECT delivery_id,request_key,target,parts,state FROM deliveries
            WHERE source_session=? AND mode='display' AND
               (request_key IN (?,?,?) OR delivery_id=? OR substr(request_key,1,?)=?) ORDER BY created,delivery_id""",
        (row["session_id"], *exact, "turn:" + turn, row["explicit_delivery_id"], len(prefix := "subturn-final:" + turn + ":"), prefix),
    )
    matches = []
    for delivery in rows:
        target = json.loads(delivery["target"])
        if any(target.get(key) != effective.get(key) for key in ("platform", "team", "channel", "thread")):
            continue
        matches.append(delivery)
    direct = [d for d in matches if d["request_key"] in exact]
    keys = direct or matches
    visible = [{"delivery_id": d["delivery_id"], "parts": json.loads(d["parts"])}
               for d in keys if d["state"] == "delivered"]
    if visible:
        return {"status": "visible_input_reply" if direct else "visible_turn_reply",
                "deliveries": visible}
    if keys:
        return {"status": "no_visible_reply", "delivery_states": [d["state"] for d in keys]}
    # Core may not have a final delivery record for legacy or explicit-final
    # paths. Missing custody is not proof the user received nothing.
    result = json.loads(row["turn_result"] or "{}")
    if result.get("disposition") == "no_reply" or row["disposition"] == "no_reply" or row["explicit_silent"] == 1:
        return {"status": "no_visible_reply"}
    return {"status": "reply_evidence_missing"}


_SELECT = f"""
    SELECT i.item_id,i.session_id,i.turn_id,i.created,i.actor,i.parts,i.disposition,
           t.target AS turn_target,t.result AS turn_result,
           json_extract(s.data,'$.target') AS session_target,
           CASE WHEN json_extract(s.data,'$.config.explicit_final_turn_id')=t.turn_id
                THEN json_extract(s.data,'$.config.explicit_final_delivery_id') END AS explicit_delivery_id,
           CASE WHEN json_extract(s.data,'$.config.explicit_final_turn_id')=t.turn_id
                THEN json_extract(s.data,'$.config.explicit_final_silent') END AS explicit_silent,
           {_SESSION_FIELDS}
      FROM inbox i JOIN sessions s USING(session_id)
      JOIN turns t ON t.session_id=i.session_id AND t.turn_id=i.turn_id
     WHERE {_persistent_input()}
"""


def _input(db, row):
    return {"item_id": row["item_id"], "turn_id": row["turn_id"], "created": row["created"],
            "parts": json.loads(row["parts"]), "reply": _reply(db, row)}


def turn_pair(obs, item_id, visibility, *, db_path=CORE_DB):
    index = dict(preference_ids(obs))
    session = index.get(item_id)
    if session is None:
        raise ValueError("Input ID not in the dispatched Preference window")
    with closing(_read_only(db_path)) as db:
        db.execute("BEGIN")
        row = db.execute(_SELECT + " AND i.item_id=? AND i.session_id=?",
                         (item_id, session["session_id"])).fetchone()
        if (row is None or not _private(row, visibility) or row["actor"] != _owner(row)
                or not obs["cursor_ts"] < row["created"] <= obs["owner_deltas"]["max_ts"]):
            return {"item_id": item_id, "status": "input_evidence_missing_or_not_visible"}
        peers = [peer["item_id"] for peer in db.execute(
            _SELECT + """
            AND i.session_id=? AND i.turn_id=? AND i.actor=? AND i.created>? AND i.created<=?
            ORDER BY i.created,i.item_id
            """, (row["session_id"], row["turn_id"], row["actor"], obs["cursor_ts"],
                  obs["owner_deltas"]["max_ts"]))
            if index.get(peer["item_id"]) == session and _private(peer, visibility)]
        neighbors = {}
        for label, op, order in (("previous", "<", "DESC"), ("next", ">", "ASC")):
            # Distinct completed turn; never load later evidence beyond the run.
            neighbor = db.execute(_SELECT + f"""
                AND i.session_id=? AND i.actor=? AND i.turn_id<>?
                AND (i.created,i.item_id) {op} (?,?) AND i.created<=?
                ORDER BY i.created {order},i.item_id {order} LIMIT 1
            """, (row["session_id"], row["actor"], row["turn_id"], row["created"], item_id,
                  obs["owner_deltas"]["max_ts"])).fetchone()
            neighbors[label] = _input(db, neighbor) if neighbor is not None else None
        return {"session_id": row["session_id"], "status": "available",
                "input": _input(db, row), "turn_user_input_ids": peers, **neighbors}


def pair_slice(pair, part):
    """Default point-read gives actionable excerpts plus explicit full-field reads."""
    if part == "all" or pair.get("status") != "available":
        return pair
    if part != "context":
        segment, _, field = part.partition("-")
        chosen = pair.get(segment)
        return chosen.get(field) if chosen is not None and field else chosen
    def preview(parts, limit=240):
        result = []
        for entry in parts[:3]:
            text = entry.get("text") or ""
            result.append({"kind": entry.get("kind"), "preview": text[:limit],
                           "chars": len(text), "more": len(text) > limit})
        return {"part_count": len(parts), "preview": result}
    def summary(row, name):
        if row is None:
            return None
        deliveries = row["reply"].get("deliveries", [])
        return {"item_id": row["item_id"], "turn_id": row["turn_id"],
                "input": preview(row["parts"]),
                "reply": {"status": row["reply"]["status"], "delivery_count": len(deliveries),
                          "preview": [{"id": d["delivery_id"], **preview(d["parts"])}
                                      for d in deliveries[:2]]},
                "full": [f"--part {name}-parts", f"--part {name}-reply"]}
    return {"session_id": pair["session_id"], "status": pair["status"],
            "turn_user_input_ids": pair["turn_user_input_ids"],
            **{name: summary(pair[name], name) for name in ("input", "previous", "next")}}
