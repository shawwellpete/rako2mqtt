"""Structured frame log: one JSON line per bridge-facing event (0.4.4).

The Rako bridge keeps no on-device history, so this file IS the Rako-side log:
every command we transmit (tx), every status frame the bridge broadcasts (rx,
including frames we can't decode), and every command that produced no echo
after exhausting its retry budget (dropped). Correlating tx against rx answers
the question no other surface can: did the bridge silently drop a command?

Events are line-delimited JSON so post-incident forensics is a one-liner:

    jq 'select(.room == 41 and .ch == 14)' frames.jsonl

Failure policy: logging must never take the bridge down. Any OSError (missing
mount, read-only filesystem, disk full) disables the log with a single warning
and the bridge carries on.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import IO

from .config import FrameLogConfig

log = logging.getLogger(__name__)


class FrameLog:
    def __init__(self, config: FrameLogConfig) -> None:
        self._path = Path(config.path)
        self._max_bytes = max(0, config.max_bytes)
        self._backups = max(0, config.backups)
        self._fh: IO[str] | None = None
        self._disabled = False

    def log(self, ev: str, **fields: object) -> None:
        """Append one event line. `ev` is the event kind (tx, rx, rx_undecodable,
        dropped); fields are event-specific. Timestamps are added here so all
        callers stamp consistently.
        """
        if self._disabled:
            return
        record: dict[str, object] = {
            "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "ev": ev,
        }
        record.update({k: v for k, v in fields.items() if v is not None})
        try:
            fh = self._ensure_open()
            if self._max_bytes and fh.tell() >= self._max_bytes:
                fh = self._rotate()
            fh.write(json.dumps(record) + "\n")
            fh.flush()
        except OSError as exc:
            self._disabled = True
            log.warning("frame log disabled (cannot write %s): %s", self._path, exc)

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def _ensure_open(self) -> IO[str]:
        if self._fh is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self._path.open("a", encoding="utf-8")
            log.info("frame log writing to %s", self._path)
        return self._fh

    def _rotate(self) -> IO[str]:
        """Size-based rotation: frames.jsonl -> .1 -> .2 ... oldest dropped."""
        self.close()
        if self._backups > 0:
            for i in range(self._backups - 1, 0, -1):
                src = self._path.with_name(f"{self._path.name}.{i}")
                if src.exists():
                    os.replace(src, self._path.with_name(f"{self._path.name}.{i + 1}"))
            os.replace(self._path, self._path.with_name(f"{self._path.name}.1"))
        else:
            self._path.unlink(missing_ok=True)
        self._fh = self._path.open("a", encoding="utf-8")
        return self._fh
