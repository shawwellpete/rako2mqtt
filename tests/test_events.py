"""FrameLog: JSONL append, rotation, and never-crash failure policy (0.4.4)."""

import json

from rako2mqtt.config import FrameLogConfig
from rako2mqtt.events import FrameLog


def _lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_writes_one_json_line_per_event(tmp_path):
    path = tmp_path / "frames.jsonl"
    flog = FrameLog(FrameLogConfig(path=str(path)))
    flog.log("tx", transport="http", room=41, ch=14, level=255)
    flog.log("rx", room=41, ch=14, cmd="SET_LEVEL", level=255)
    flog.close()
    records = _lines(path)
    assert len(records) == 2
    assert records[0]["ev"] == "tx"
    assert records[0]["room"] == 41
    assert records[0]["ch"] == 14
    assert "ts" in records[0]
    assert records[1]["ev"] == "rx"
    assert records[1]["cmd"] == "SET_LEVEL"


def test_none_fields_are_omitted(tmp_path):
    path = tmp_path / "frames.jsonl"
    flog = FrameLog(FrameLogConfig(path=str(path)))
    flog.log("tx", room=45, ch=0, level=None, scene=2)
    flog.close()
    (record,) = _lines(path)
    assert "level" not in record
    assert record["scene"] == 2


def test_rotation_keeps_backups(tmp_path):
    path = tmp_path / "frames.jsonl"
    # Tiny max_bytes so every write after the first triggers rotation.
    flog = FrameLog(FrameLogConfig(path=str(path), max_bytes=10, backups=2))
    for i in range(4):
        flog.log("tx", n=i)
    flog.close()
    assert path.exists()
    assert path.with_name("frames.jsonl.1").exists()
    assert path.with_name("frames.jsonl.2").exists()
    assert not path.with_name("frames.jsonl.3").exists()
    # Newest record stays in the live file.
    assert _lines(path)[-1]["n"] == 3


def test_creates_parent_directory(tmp_path):
    path = tmp_path / "sub" / "dir" / "frames.jsonl"
    flog = FrameLog(FrameLogConfig(path=str(path)))
    flog.log("tx", room=1)
    flog.close()
    assert path.exists()


def test_unwritable_path_disables_quietly(tmp_path):
    # A missing mount / read-only fs must disable the log, never raise.
    flog = FrameLog(FrameLogConfig(path="/proc/definitely/not/writable/frames.jsonl"))
    flog.log("tx", room=1)  # must not raise
    flog.log("tx", room=2)  # already disabled, still must not raise
    flog.close()
