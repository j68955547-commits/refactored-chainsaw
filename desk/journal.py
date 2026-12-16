"""Append-only hash-chained journal. A failed or tampered write is a hard stop."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from desk.errors import JournalCorrupt

GENESIS = "0" * 64
LOGGER_ID = "role-logger"


def event_hash(body: dict[str, object]) -> str:
    data = {key: value for key, value in body.items() if key != "hash"}
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


class Journal:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.corrupt = ""
        self._seq = 0
        self._tail = GENESIS
        try:
            events = self._read_and_verify()
        except JournalCorrupt as exc:
            self.corrupt = str(exc)
            return
        if events:
            self._seq = int(events[-1]["seq"])
            self._tail = str(events[-1]["hash"])

    def read(self) -> list[dict[str, object]]:
        if self.corrupt:
            raise JournalCorrupt(self.corrupt)
        return self._read_and_verify()

    def append(self, event: dict[str, object]) -> dict[str, object]:
        if self.corrupt:
            raise OSError(self.corrupt)
        if self.path.is_symlink():
            raise OSError("journal symlink refused")
        body = dict(event)
        body.pop("hash", None)
        body["seq"] = self._seq + 1
        body["prev_hash"] = self._tail
        body["logged_by"] = LOGGER_ID
        body["hash"] = event_hash(body)
        line = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
        fd = os.open(self.path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        self._seq = int(body["seq"])
        self._tail = str(body["hash"])
        return body

    def _read_and_verify(self) -> list[dict[str, object]]:
        if not self.path.exists():
            return []
        if self.path.is_symlink():
            raise JournalCorrupt("journal symlink refused")
        events: list[dict[str, object]] = []
        previous = GENESIS
        expected_seq = 1
        with self.path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise JournalCorrupt(f"line {line_number} is not json") from exc
                if not isinstance(event, dict):
                    raise JournalCorrupt(f"line {line_number} is not an object")
                if event.get("hash") != event_hash(event):
                    raise JournalCorrupt(f"line {line_number} hash mismatch")
                if event.get("prev_hash") != previous:
                    raise JournalCorrupt(f"line {line_number} chain break")
                if event.get("seq") != expected_seq:
                    raise JournalCorrupt(f"line {line_number} sequence break")
                if event.get("logged_by") != LOGGER_ID:
                    raise JournalCorrupt(f"line {line_number} was not written by the logger")
                events.append(event)
                previous = str(event["hash"])
                expected_seq += 1
        return events
