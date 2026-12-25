"""同じラベルでの再実行を集計で混ぜないことのテスト。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from nvme_raid_bench import cli


def _row(repeat: int, bw_mb: float, run: str | None = None, target: str = "fs", suite: str = "cdm") -> dict[str, Any]:
    """results.jsonl の1行 (集計に使う項目だけ)。run を省くと古い形式になる。"""
    row = {"suite": suite, "test": "SEQ_read", "targets": [target], "repeat": repeat,
           "bw_bytes": bw_mb * 1e6, "iops": 1.0, "wall_s": 1.0}
    return row if run is None else {"run": run, **row}


def _bw(rows: list[dict[str, Any]]) -> list[float]:
    return [r["bw_bytes"] / 1e6 for r in rows]


def test_rerun_replaces_only_the_same_measurement() -> None:
    # 対象や suite を分けて同じラベルに書き足した分は残し、やり直した計測だけ前回の分を除く
    rows = [_row(1, 100, "a"), _row(2, 101, "a"), _row(1, 50, "b", target="nvme0"), _row(1, 60, "c", suite="coldread"),
            _row(1, 200, "d")]
    assert sorted(_bw(cli.latest_rows(rows))) == [50, 60, 200]


def test_rows_without_run_id_are_split_by_repeat() -> None:
    old = [_row(1, 100), _row(2, 101), _row(3, 102)]
    assert _bw(cli.latest_rows(old)) == [100, 101, 102]
    # 途中で止めた実行の後のやり直しと、新しい形式でのやり直し
    assert _bw(cli.latest_rows(old[:2] + [_row(1, 200), _row(2, 201), _row(3, 202)])) == [200, 201, 202]
    assert _bw(cli.latest_rows(old + [_row(1, 300, "a")])) == [300]


def test_compare_uses_latest_run_unless_all_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_row(1, 100, "a"), _row(1, 300, "b")]
    (tmp_path / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(cli, "console", Console(width=200))
    cli.show_compare([tmp_path])
    out = capsys.readouterr().out
    assert "300 MB/s" in out and "1 件は集計に入れていません" in out
    cli.show_compare([tmp_path], all_runs=True)
    assert "200 MB/s" in capsys.readouterr().out
