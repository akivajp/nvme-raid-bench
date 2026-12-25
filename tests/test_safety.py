"""消してよいものだけを消すこと・計測条件が揃っていることのテスト (fio・sudo は動かさない)。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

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
        os.setxattr(tmp_path / name, cli._MARK, b"1")
    cli.prepare_file_target(Target("fs", "file", tmp_path / "t"), 1024)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t.0.bak", "t.log"]


def test_prepare_refuses_files_without_the_mark(tmp_path: Path, commands: list[list[str]]) -> None:
    # 目印のあるものと混ざっていても、1つでも目印が無ければ何も消さない
    for name in ("t", "t.0"):
        (tmp_path / name).write_text("mine")
    os.setxattr(tmp_path / "t", cli._MARK, b"1")
    with pytest.raises(SystemExit) as e:
        cli.prepare_file_target(Target("fs", "file", tmp_path / "t"), 1024)
    assert (tmp_path / "t").read_text() == (tmp_path / "t.0").read_text() == "mine"
    # 前の版のファイルを持っている人への案内 (消すのは目印の無いものだけ)
    assert "前の版" in str(e.value) and f"rm -- {tmp_path / 't.0'}" in str(e.value)
    assert commands == []


def test_prepare_does_not_follow_symlinks(tmp_path: Path, commands: list[list[str]]) -> None:
    made = tmp_path / "made"
    made.write_text("x")
    os.setxattr(made, cli._MARK, b"1")
    for name, dest in (("t", made), ("u", tmp_path / "missing")):
        (tmp_path / name).symlink_to(dest)
        with pytest.raises(SystemExit):
            cli.prepare_file_target(Target("fs", "file", tmp_path / name), 1024)


FIO_JSON = json.dumps({"jobs": [{"jobname": "fs", "read": {"io_bytes": 1, "bw_bytes": 1, "iops": 1, "runtime": 1},
                                 "write": {"io_bytes": 0}}]})


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tests: list[dict[str, Any]], *argv: str,
         interrupt: bool = False, precondition: bool = False) -> None:
    """偽の fio (指定のファイルを消して作り直す) で run を動かす。"""
    def fake(cmd: list[str], **kw: object) -> str:
        opts = dict(a[2:].split("=", 1) for a in cmd if a.startswith("--") and "=" in a)
        if cmd[0] == "fio":
            if "filename" in opts:
                names = [Path(opts["filename"])]
            else:
                names = [Path(opts["directory"]) / opts["filename_format"].replace("$jobnum", str(i)) for i in range(2)]
            if opts["rw"] == "write":
                for f in names:
                    f.unlink(missing_ok=True)
                    f.write_text("fio")
            if interrupt:
                raise KeyboardInterrupt
        return FIO_JSON

    monkeypatch.setattr(cli, "run_cmd", fake)
    monkeypatch.setattr(cli.os, "sync", lambda: None)
    monkeypatch.setattr(cli, "REPO", tmp_path)
    base = {"bs": "1m", "iodepth": 1, "numjobs": 1}
    cfg = {
        "defaults": {"ioengine": "psync", "direct": 0, "runtime": 1, "ramp_time": 0, "repeats": 1, "size": "1m"},
        "targets": {"fs": {"kind": "file", "path": str(tmp_path / "t")}},
        "suites": {"s": {"precondition": precondition, "tests": [{**base, **t} for t in tests]}},
    }
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(sys, "argv", ["nvme-bench", "run", "--config", str(tmp_path / "c.yaml"), "--label", "x",
                                      "--suite", "s", "--target", "fs", "--no-env", *argv])
    cli.main()


WRITE = {"name": "w", "rw": "write"}


def test_own_files_can_be_recreated_and_runs_are_separated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # fio がファイルを作り直しても目印が残り、続けて実行できる。行には実行ごとに同じ ID が付く
    tests = [WRITE, {**WRITE, "name": "w2", "separate_files": True, "numjobs": 2}]
    _run(tmp_path, monkeypatch, tests, precondition=True)
    _run(tmp_path, monkeypatch, tests, precondition=True)
    rows = cli.load_rows(tmp_path / "runs" / "x")
    assert len(rows) == 4 and all(r["run"] for r in rows)
    assert rows[0]["run"] == rows[1]["run"]


def test_interrupted_file_can_be_recreated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, monkeypatch, [WRITE], precondition=True, interrupt=True)
    _run(tmp_path, monkeypatch, [WRITE], precondition=True)


@pytest.mark.parametrize(("test", "argv", "precondition"), [
    (WRITE, [], False),
    (WRITE, ["--no-precondition"], True),
    ({"name": "r", "rw": "read"}, [], False),  # 範囲がファイルより大きいと、読み込みでも fio が作り直す
])
def test_user_file_is_refused_without_precondition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test: dict[str, Any], argv: list[str], precondition: bool
) -> None:
    (tmp_path / "t").write_text("mine")
    with pytest.raises(SystemExit, match="目印の無い"):
        _run(tmp_path, monkeypatch, [test], *argv, precondition=precondition)
    assert (tmp_path / "t").read_text() == "mine"


def test_reading_a_whole_user_file_does_not_mark_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # readonly を付け忘れた自分のファイルを読むだけの計測は通す。ただし、次に消してよいものとは見なさない
    (tmp_path / "t").write_text("mine")
    _run(tmp_path, monkeypatch, [{"name": "r", "rw": "read", "size": "full"}])
    assert not cli.is_marked(tmp_path / "t")
