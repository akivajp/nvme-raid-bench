"""消してよいものだけを消すこと・計測条件が揃っていることのテスト (fio・sudo は動かさない)。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from nvme_raid_bench import cli
from nvme_raid_bench.fio import Target


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """外部コマンドを実行せずに記録する。"""
    calls: list[list[str]] = []

    def fake(cmd: list[str], **kw: object) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr(cli, "run_cmd", fake)
    monkeypatch.setattr(cli.os, "sync", lambda: None)
    return calls


def test_pre_discard_needs_allow_destroy_even_for_read_only_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]
) -> None:
    # 読み込みの test だけの suite でも、pre_discard (TRIM) は中身を消す
    cfg = {
        "defaults": {"ioengine": "io_uring", "direct": 1, "runtime": 1, "ramp_time": 0, "repeats": 1, "size": "1m"},
        "targets": {"dev": {"kind": "device", "path": "/dev/nvme99n1"}},
        "suites": {"s": {"pre_discard": True, "pre_idle": 0,
                         "tests": [{"name": "r", "rw": "read", "bs": "1m", "iodepth": 1, "numjobs": 1}]}},
    }
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(cli, "REPO", tmp_path)
    argv = ["nvme-bench", "run", "--config", str(path), "--label", "x", "--suite", "s", "--target", "dev", "--no-env"]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        cli.main()
    except SystemExit as e:
        assert "--allow-destroy" in str(e)
    except Exception:  # noqa: BLE001 - 確認を素通りした後の失敗は、下の記録で判定する
        pass
    assert not any(c[0] == "blkdiscard" for c in commands)


def test_nocow_is_applied_to_an_existing_directory(tmp_path: Path, commands: list[list[str]]) -> None:
    # 前回 chattr に失敗してディレクトリだけ残った場合などに、CoW のまま nocow として測らない
    d = tmp_path / "nocow"
    d.mkdir()
    cli.prepare_file_target(Target("fs_nocow", "file", d / "fio-testfile", nocow=True), 1024)
    assert commands[0] == ["chattr", "+C", str(d)]


def test_prepare_removes_only_numbered_job_files(tmp_path: Path, commands: list[list[str]]) -> None:
    for name in ("t", "t.0", "t.12", "t.log", "t.0.bak"):
        (tmp_path / name).write_text("x")
    cli.prepare_file_target(Target("fs", "file", tmp_path / "t"), 1024)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t.0.bak", "t.log"]
