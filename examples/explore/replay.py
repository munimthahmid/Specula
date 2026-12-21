"""Replay the Transactions.tla path on SQLite and emit observed Specular events."""

import json
import sqlite3
import sys
import time
from contextlib import closing


def replay(db: sqlite3.Connection, states: list[dict]) -> None:
    db.execute("CREATE TABLE counter (value INTEGER)")
    db.execute("INSERT INTO counter VALUES (0)")
    for step, state in enumerate(states):
        action = state["#meta"]["action"]
        if action == "Write":
            db.execute("UPDATE counter SET value = ?", (int(state["input"]["#bigint"]),))
        elif action in ("Begin", "Commit", "Rollback"):
            db.execute(action)
        elif action != "Init" or step != 0:
            raise ValueError(f"unknown action {action}")
        value = db.execute("SELECT value FROM counter").fetchone()[0]
        observed = {"value": value, "active": db.in_transaction}
        event = {"name": action, "nid": "sqlite", "state": observed}
        print(json.dumps({"tag": "trace", "ts": time.time_ns(), "event": event}))
        expected = {"value": int(state["value"]["#bigint"]), "active": state["active"]}
        if observed != expected:
            sys.exit(f"step {step} ({action}) expected {expected}, observed {observed}")


if __name__ == "__main__":
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
        replay(connection, json.load(sys.stdin)["states"])
