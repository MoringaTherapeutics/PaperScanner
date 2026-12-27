"""Run tracking. A run is recorded when it starts, updated while it works, and closed however it ends.

Every method commits, so call them only between units of work (after a commit or rollback).
"""
from __future__ import annotations

import json
import os

STALE_MINUTES = 15  # no heartbeat for this long = the process is gone


class RunLog:
    def __init__(self, conn, version: str):
        self.conn, self.stage_name = conn, "starting"
        # A killed run cannot close itself, so the next run does it.
        conn.execute(
            "UPDATE execution_log SET status='died', errors=COALESCE(errors, 'stopped without finishing during: ' || "
            "COALESCE(stage, 'unknown')) WHERE status='running' "
            f"AND heartbeat_at < now() - interval '{STALE_MINUTES} minutes'")
        repo, run = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_RUN_ID")
        self.exec_id = conn.execute(
            "INSERT INTO execution_log(started_at, heartbeat_at, status, stage, software_version, trigger, run_url) "
            "VALUES (clock_timestamp(), clock_timestamp(), 'running', 'starting', %s, %s, %s) RETURNING exec_id",
            [version, os.environ.get("GITHUB_EVENT_NAME", "local"),
             f"https://github.com/{repo}/actions/runs/{run}" if repo and run else None]).fetchone()[0]
        conn.commit()

    def beat(self) -> None:
        self.conn.execute("UPDATE execution_log SET heartbeat_at=clock_timestamp(), stage=%s WHERE exec_id=%s",
                          [self.stage_name, self.exec_id])
        self.conn.commit()

    def event(self, message: str, level: str = "info", ref_id: str | None = None) -> None:
        message = message.replace("\x00", "")[:2000]
        print(f"[{level}] {self.stage_name}: {message}" + (f" ({ref_id})" if ref_id else ""), flush=True)
        self.conn.execute(
            "INSERT INTO run_events(exec_id, at, level, stage, ref_id, message) VALUES (%s, clock_timestamp(), %s, %s, %s, %s)",
            [self.exec_id, level, self.stage_name, ref_id, message])
        self.beat()

    def stage(self, name: str) -> None:
        self.stage_name = name
        self.event("started")

    def finish(self, status: str, report: dict) -> None:
        self.conn.execute(
            "UPDATE execution_log SET finished_at=clock_timestamp(), heartbeat_at=clock_timestamp(), status=%s, stage=%s, "
            "report=%s, errors=%s WHERE exec_id=%s",
            [status, self.stage_name, json.dumps(report, default=str).replace("\\u0000", ""),
             "; ".join(map(str, report["errors"])).replace("\x00", "") or None, self.exec_id])
        self.conn.commit()
