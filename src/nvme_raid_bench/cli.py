"""nvme-bench コマンドの入口。

サブコマンド:
  run      設定ファイルの suite を指定した対象で流し、runs/<label>/ に結果を保存する
  compare  複数の runs/<label>/results.jsonl を並べて比較表を出す
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console
from rich.logging import RichHandler
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.table import Table

from .fio import (
    FioResult,
    Target,
    TestSpec,
    build_command,
    build_precondition_command,
    device_busy_reasons,
    parse_fio_json,
    parse_size,
)
from .monitor import TempMonitor, nvme_hwmon_paths, smart_thermal_all

console = Console()
log = logging.getLogger("nvme-bench")

REPO = Path(__file__).resolve().parents[2]

# 設定ファイルの defaults をコマンドラインで上書きできる項目 (引数名 → 設定キー)
_OVERRIDES = {
    "runtime": "runtime",
    "ramp_time": "ramp_time",
    "repeats": "repeats",
    "size": "size",
    "cooldown": "cooldown",
}


# 計測用にこのツールが作ったファイルの目印 (拡張属性)。名前や置き場所ではなくファイル自体に付くので、
# 同じ名前で利用者が置き直したファイルとは区別できる
_MARK = "user.nvme-raid-bench"


def setup_logging(log_path: Path | None) -> None:
    """コンソール (rich) とログファイルの両方に日時付きで出力する。"""
    handlers: list[logging.Handler] = [RichHandler(console=console, show_path=False)]
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        handlers.append(fh)
    logging.basicConfig(level=logging.INFO, format="%(message)s", handlers=handlers, force=True)


def load_config(args: argparse.Namespace) -> dict[str, Any]:
    """YAML を読み、コマンドライン引数で defaults を上書きした実効設定を返す。"""
    with open(args.config, encoding="utf-8") as f:
        cfg: dict[str, Any] = yaml.safe_load(f) or {}
    defaults = cfg.setdefault("defaults", {})
    for arg_name, key in _OVERRIDES.items():
        v = getattr(args, arg_name, None)
        if v is not None:
            defaults[key] = v
    return cfg


def make_target(name: str, d: dict[str, Any]) -> Target:
    """設定の targets の1項目から Target を作る (~ を展開する)。"""
    return Target(
        name=name,
        kind=d["kind"],
        path=Path(os.path.expanduser(d["path"])),
        readonly=bool(d.get("readonly", False)),
        nocow=bool(d.get("nocow", False)),
    )


def target_size(target: Target, default_size: int) -> int:
    """対象の大きさ (バイト)。生デバイスは sysfs から、ファイルは実サイズ (無ければ既定値)。"""
    if target.is_device:
        # /sys/block/<dev>/size は 512 バイト単位 (論理セクタサイズに関係なく)
        return int(Path(f"/sys/block/{target.path.name}/size").read_text()) * 512
    if target.path.exists():
        return target.path.stat().st_size
    return default_size


def run_cmd(cmd: list[str], *, sudo: bool = False, timeout: float | None = None) -> str:
    """コマンドを実行して標準出力を返す。失敗したら標準エラーごと例外にする。"""
    full = (["sudo", "-n"] if sudo else []) + cmd
    proc = subprocess.run(full, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"コマンドが失敗しました ({proc.returncode}): {shlex.join(full)}\n{proc.stderr.strip()}")
    return proc.stdout


def check_destroy_allowed(targets: list[Target], allowed: list[str], writes: bool) -> None:
    """生デバイスへ書き込む前の安全確認。問題があれば理由を表示して終了する。"""
    for t in targets:
        if not t.is_device or not writes:
            continue
        if str(t.path) not in allowed:
            sys.exit(f"{t.path} へ書き込みます (中身は消えます)。意図どおりなら --allow-destroy {t.path} を付けてください")
        reasons = device_busy_reasons(t.path)
        # btrfs のマルチデバイス構成に加えたデバイスはマウント一覧に載らないことがあるため、署名も見る
        fstypes = run_cmd(["lsblk", "-no", "FSTYPE", str(t.path)]).split()
        if fstypes:
            reasons.append(f"ファイルシステムの署名があります ({', '.join(fstypes)})")
        if reasons:
            sys.exit(f"{t.path} には書き込めません: " + " / ".join(reasons))


def scratch_files(target: Target) -> list[Path]:
    """計測で使う名前 (<ファイル名> と、separate_files の <ファイル名>.<ジョブ番号>) の、今あるファイル。"""
    if not target.path.parent.is_dir():
        return []
    pattern = re.escape(target.path.name) + r"(\.\d+)?"
    return sorted(f for f in target.path.parent.iterdir() if re.fullmatch(pattern, f.name))


def is_marked(path: Path) -> bool:
    """このツールが作った目印があるか。シンボリックリンクや、読めない場合は「無い」とみなす。"""
    try:
        os.getxattr(path, _MARK, follow_symlinks=False)
    except OSError:
        return False
    return True


def mark_created(target: Target, existing: list[Path]) -> None:
    """計測の前から目印なしであったもの (existing) を除き、fio が作ったファイルに目印を付ける。

    fio は書き込む前にファイルを消して作り直すことがあり、先に付けた目印は消えるため、fio の後に毎回付ける。
    """
    for f in scratch_files(target):
        if f in existing or is_marked(f):
            continue
        try:
            os.setxattr(f, _MARK, b"1", follow_symlinks=False)
        except OSError as e:
            log.warning("計測用ファイルに目印を付けられませんでした (次に作り直すときは、手で消す必要があります): %s (%s)", f, e)


def overwrites_file(target: Target, specs: list[TestSpec], recreate: bool) -> bool:
    """計測で target のファイルの中身が失われうるか。

    読み込みの test でも、範囲がファイルより大きいと fio がファイルを作り直す。
    size: full (実際の大きさに合わせる) で1つのファイルを読むだけなら、中身は変わらない。
    """
    if target.is_device or target.readonly:
        return False
    return recreate or any(s.is_write or s.size != "full" or s.separate_files for s in specs)


def check_file_ownership(target: Target) -> None:
    """計測用の名前のファイルに、このツールが作った目印の無いものがあれば、消さずに終了する。"""
    foreign = [f for f in scratch_files(target) if not is_marked(f)]
    if not foreign:
        return
    sys.exit(
        f"対象 {target.name} の場所に、このツールが作った目印の無いファイルがあります。計測すると中身が失われるため中止しました:\n"
        + "".join(f"  {f}\n" for f in foreign)
        + "- 自分のファイルなら: 設定の path を別の場所にするか、読むだけの計測なら設定に readonly: true を付けてください\n"
        + "- 前の版の nvme-bench が作った計測用のファイルなら (前の版は目印を付けていません。強制終了などで付かないこともあります): "
        + "不要なことを確認し、次のコマンドで消してからやり直してください\n"
        + f"  {shlex.join(['rm', '--', *map(str, foreign)])}"
    )


def prepare_file_target(target: Target, size_bytes: int) -> None:
    """btrfs 上の計測用ファイルを作り直す。置き場所のサブボリュームが無ければ作る。

    RAID0 化の後も計測のたびに作り直すことで、ファイルが新しい構成で配置されることを保証する。
    消すのは、このツールが作った目印のあるファイルだけ。
    """
    check_file_ownership(target)
    parent = target.path.parent
    if not parent.exists():
        if target.nocow:
            # 空のディレクトリに +C を付けると、中に作るファイルが NOCOW (= NODATASUM) を引き継ぐ。
            # 既にデータのあるファイルには付けられないため、ディレクトリで指定する
            parent.mkdir(parents=True)
            log.info("nocow のディレクトリを作成しました: %s", parent)
        else:
            # snapper のスナップショットに含まれないよう、入れ子のサブボリュームにする (root 不要)
            run_cmd(["btrfs", "subvolume", "create", str(parent)])
            log.info("サブボリュームを作成しました: %s", parent)
    if target.nocow:
        # 既にあるディレクトリにも毎回付ける (付いていないと、CoW のファイルを nocow の結果として記録してしまう)
        run_cmd(["chattr", "+C", str(parent)])
    # ジョブごとの別ファイル (separate_files、<ファイル名>.<ジョブ番号>) の残りも消す
    for f in scratch_files(target):
        f.unlink()
    log.info("計測用ファイルを作成します: %s (%.1f GiB)", target.path, size_bytes / 1024**3)
    try:
        run_cmd(build_precondition_command(target, size_bytes))
    finally:
        mark_created(target, [])  # 途中で止めても、書きかけのファイルを次の実行で作り直せるようにする
    # 書き込み直後の状態を揃えるため、ファイルシステムの書き出しを待つ
    os.sync()


def drop_caches() -> None:
    """ページキャッシュを捨てる (要 sudo)。モデルを初めて読み込むときの状態を再現する。"""
    os.sync()
    run_cmd(["sysctl", "-w", "vm.drop_caches=3"], sudo=True)


def fmt_bw(bw_bytes: float) -> str:
    """帯域を MB/s (10進。CrystalDiskMark と同じ) で表示する。"""
    return f"{bw_bytes / 1e6:,.0f} MB/s"


def run_suite(args: argparse.Namespace) -> None:
    """run サブコマンド: suite を対象ごと (または同時) に流して結果を保存する。"""
    cfg = load_config(args)
    defaults = cfg["defaults"]
    suite = cfg["suites"][args.suite]
    out_dir = REPO / "runs" / args.label
    out_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(Path(args.log) if args.log else out_dir / "run.log")

    targets = [make_target(n, cfg["targets"][n]) for n in args.target]
    specs = [TestSpec.from_dict(t, defaults) for t in suite["tests"]]
    # コマンドラインで指定した時間・回数は、test ごとの指定よりも優先する
    # (size は test ごとの範囲 (300g / full 等) に意味があるため、defaults の上書きに留める)
    for key in ("runtime", "ramp_time", "repeats"):
        v = getattr(args, key, None)
        if v is not None:
            for s in specs:
                setattr(s, key, v)
    if args.only:
        specs = [s for s in specs if any(o in s.name for o in args.only)]
    # 書き埋め (precondition) と TRIM (pre_discard) も中身を消すので、test が読み込みだけでも確認する
    has_writes = any(s.is_write for s in specs) or bool(suite.get("precondition")) or bool(suite.get("pre_discard"))
    check_destroy_allowed(targets, args.allow_destroy or [], has_writes)

    # 読み取り専用の対象には書き込みの計測をしない
    def applicable(spec: TestSpec, group: list[Target]) -> bool:
        return not (spec.is_write and any(t.readonly for t in group))

    # 同時計測の suite は全対象を1グループ、そうでなければ対象ごとに1グループ
    groups = [targets] if suite.get("concurrent") else [[t] for t in targets]
    plan = [(g, s, r) for g in groups for s in specs if applicable(s, g) for r in range(s.repeats)]
    if not plan:
        sys.exit("実行する計測がありません (読み取り専用の対象に書き込みの計測だけを指定していないか確認してください)")

    # 利用者のファイルを消したり上書きしたりしないよう、TRIM などを始める前に確認する
    recreate = bool(suite.get("precondition")) and not args.no_precondition
    for t in targets:
        if overwrites_file(t, [s for g, s, _ in plan if t in g], recreate):
            check_file_ownership(t)

    # 実行時の設定を残す (この run で使う対象と suite の分だけ)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_key = f"{stamp}-{os.getpid()}"  # この実行の ID。results.jsonl は追記なので、前回までの行と見分けるために各行へ書く
    effective = {
        "run": run_key,
        "argv": sys.argv,
        "defaults": defaults,
        "suite": {args.suite: suite},
        "targets": {t.name: cfg["targets"][t.name] for t in targets},
    }
    (out_dir / f"config-{args.suite}-{stamp}.yaml").write_text(yaml.safe_dump(effective, allow_unicode=True, sort_keys=False))
    log.info("設定: suite=%s 対象=%s defaults=%s", args.suite, [t.name for t in targets], defaults)

    # 計測環境の記録 (初回のみ。RAID 化の前後でラベルを分ければ、それぞれに残る)
    env_md = out_dir / "env.md"
    if not env_md.exists() and not args.no_env:
        log.info("計測環境を記録します: %s", env_md)
        env_md.write_text(run_cmd([str(REPO / "scripts" / "collect-env.sh")], timeout=120))

    ctrls = sorted(nvme_hwmon_paths())
    need_sudo = any(t.is_device for t in targets)
    default_size = parse_size(defaults["size"])
    (out_dir / "fio").mkdir(exist_ok=True)
    (out_dir / "temps").mkdir(exist_ok=True)

    # 前処理: 生デバイスの TRIM、計測範囲の書き埋め、計測用ファイルの作り直し
    for t in targets:
        if t.is_device and suite.get("pre_discard"):
            log.info("%s を TRIM します (SLC キャッシュを空きの多い状態に戻す)", t.path)
            run_cmd(["blkdiscard", "-f", str(t.path)], sudo=True, timeout=600)
            idle = int(suite.get("pre_idle", 60))
            log.info("TRIM 後に %d 秒待ちます", idle)
            time.sleep(idle)
        if not suite.get("precondition") or args.no_precondition:
            continue
        if t.kind == "file" and not t.readonly:
            prepare_file_target(t, default_size)
        elif t.is_device:
            log.info("%s の先頭 %.1f GiB を書き埋めます", t.path, default_size / 1024**3)
            run_cmd(build_precondition_command(t, default_size), sudo=True)

    results_path = out_dir / "results.jsonl"
    with Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TextColumn("残り"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(args.suite, total=len(plan))
        for group, spec, rep in plan:
            names = "+".join(t.name for t in group)
            run_id = f"{args.suite}__{names}__{spec.name}__r{rep + 1}__{datetime.now().strftime('%H%M%S')}"
            progress.update(task, description=f"{names} {spec.name} ({rep + 1}/{spec.repeats})")

            if spec.drop_caches:
                drop_caches()
            bw_prefix = None
            if spec.bw_log:
                (out_dir / "bwlog").mkdir(exist_ok=True)
                bw_prefix = out_dir / "bwlog" / run_id
            cmd = build_command(spec, [(t, target_size(t, default_size)) for t in group], bw_log_prefix=bw_prefix)

            thermal_before = smart_thermal_all(ctrls)
            with TempMonitor(float(defaults.get("temp_interval", 1.0))) as mon:
                writable = [t for t in group if not t.is_device and not t.readonly]
                foreign = {t.name: [f for f in scratch_files(t) if not is_marked(f)] for t in writable}
                t0 = time.monotonic()
                try:
                    stdout = run_cmd(cmd, sudo=need_sudo)
                    elapsed = time.monotonic() - t0  # fio の起動や end_fsync も含めた実時間
                finally:
                    for t in writable:
                        mark_created(t, foreign[t.name])
            thermal_after = smart_thermal_all(ctrls)

            raw = json.loads(stdout[stdout.index("{") :])  # fio は JSON の前に警告を出すことがある
            (out_dir / "fio" / f"{run_id}.json").write_text(json.dumps(raw, indent=1))
            (out_dir / "temps" / f"{run_id}.json").write_text(json.dumps(mon.samples))
            res: FioResult = parse_fio_json(raw)

            row = {
                "time": datetime.now().isoformat(timespec="seconds"),
                "run": run_key,
                "label": args.label,
                "suite": args.suite,
                "test": spec.name,
                "targets": [t.name for t in group],
                "repeat": rep + 1,
                "bw_bytes": res.bw_bytes,
                "iops": res.iops,
                "lat_mean_us": res.lat_mean_us,
                "lat_p99_us": res.lat_p99_us,
                "wall_s": res.wall_seconds,
                "elapsed_s": elapsed,
                "io_bytes": sum(j.io_bytes for j in res.jobs),
                "dirty_wb_max_mib": mon.max_dirty_wb_mib,
                "jobs": [vars(j) for j in res.jobs],
                "temp_max": mon.max_temps,
                "thermal_before": thermal_before,
                "thermal_after": thermal_after,
                "fio_version": raw.get("fio version"),
                "cmd": shlex.join(cmd),
            }
            with results_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

            temps = " ".join(f"{k}={v:.0f}℃" for k, v in sorted(mon.max_temps.items()))
            log.info(
                "%s %s r%d: %s, %s IOPS, 平均 %.0f μs, p99 %.0f μs, %.1f 秒 (実時間 %.1f 秒, Dirty+Writeback 最大 %.0f MiB, 最高温度 %s)",
                names, spec.name, rep + 1, fmt_bw(res.bw_bytes), f"{res.iops:,.0f}",
                res.lat_mean_us, res.lat_p99_us, res.wall_seconds, elapsed, mon.max_dirty_wb_mib, temps,
            )
            # スロットリングの累計回数が増えていたら警告する
            for c in ctrls:
                for k in ("thm_temp1_trans_count", "thm_temp2_trans_count"):
                    b, a = thermal_before.get(c, {}).get(k), thermal_after.get(c, {}).get(k)
                    if b is not None and a is not None and a > b:
                        log.warning("%s で温度によるスロットリングが発生しました (%s: %s → %s)", c, k, b, a)
            progress.advance(task)
            time.sleep(float(defaults.get("cooldown", 0)))

    log.info("完了: %s", results_path)
    show_compare([out_dir], suite_filter=args.suite)


def load_rows(run_dir: Path) -> list[dict[str, Any]]:
    """runs/<label>/results.jsonl を読む。"""
    path = run_dir / "results.jsonl"
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _row_key(row: dict[str, Any]) -> tuple[str, str, str]:
    """集計の単位 (suite, test, 対象)。"""
    return (row["suite"], row["test"], "+".join(row["targets"]))


def latest_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """(suite, test, 対象) ごとに、最後に実行した分の行だけを返す。

    1つのラベルに suite や対象を分けて何度も書き足す使い方をするため、ラベル全体の最新の実行だけに絞ると
    ほかの suite の結果が消えてしまう。そこで、同じ計測をやり直したときだけ前回の分を除く。
    実行の ID (run) が無い古い行は、繰り返しの番号 (repeat) が増えなくなった所を次の実行の始まりとみなす。
    """
    latest: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        group = latest.setdefault(_row_key(row), [])
        if group:
            prev = group[-1]
            same_run = row.get("run") == prev.get("run")
            if same_run and "run" not in row:
                same_run = row["repeat"] > prev["repeat"]
            if not same_run:
                group.clear()
        group.append(row)
    return [row for group in latest.values() for row in group]


def show_compare(run_dirs: list[Path], suite_filter: str | None = None, all_runs: bool = False) -> None:
    """ラベルごとの中央値を並べた表を出す。2つ目以降には1つ目に対する倍率を添える。

    同じ計測を同じラベルでやり直した場合は、最後の実行だけを使う (all_runs=True なら全部を混ぜる)。
    """
    # (suite, test, 対象) → ラベル → 繰り返しごとの行
    table_data: dict[tuple[str, str, str], dict[str, list[dict[str, Any]]]] = {}
    labels: list[str] = []
    for d in run_dirs:
        label = d.name
        labels.append(label)
        rows = [r for r in load_rows(d) if not suite_filter or r["suite"] == suite_filter]
        used = rows if all_runs else latest_rows(rows)
        if len(used) < len(rows):
            console.print(f"{label}: 同じ計測の前回までの {len(rows) - len(used)} 件は集計に入れていません (compare --all-runs で含められます)")
        for row in used:
            table_data.setdefault(_row_key(row), {}).setdefault(label, []).append(row)

    table = Table(title="計測結果 (繰り返しの中央値)", show_lines=False)
    for col in ("suite", "test", "対象"):
        table.add_column(col, style="cyan" if col == "test" else None)
    for label in labels:
        table.add_column(label, justify="right")

    base_label = labels[0]
    for key in sorted(table_data, key=lambda k: (k[0], k[2], _test_order(k[1]))):
        by_label = table_data[key]
        cells: list[str] = []
        base_bw = None
        for label in labels:
            rows = by_label.get(label)
            if not rows:
                cells.append("-")
                continue
            bw = statistics.median(r["bw_bytes"] for r in rows)
            iops = statistics.median(r["iops"] for r in rows)
            wall = statistics.median(r["wall_s"] for r in rows)
            cell = fmt_bw(bw)
            if "RND" in key[1]:
                cell += f"\n{iops:,.0f} IOPS"
            if key[0] in ("coldread", "sustained"):
                cell += f"\n{wall:.1f} 秒"
            if label == base_label:
                base_bw = bw
            elif base_bw:
                ratio = bw / base_bw
                color = "green" if ratio >= 1.1 else "red" if ratio <= 0.9 else "white"
                cell += f"\n[{color}]×{ratio:.2f}[/{color}]"
            cells.append(cell)
        table.add_row(*key, *cells)
    console.print(table)


def _test_order(name: str) -> tuple[int, str]:
    """表の並び順: 読み込み → 書き込み、その中は名前順。"""
    return (1 if "write" in name else 0, name)


def build_parser() -> argparse.ArgumentParser:
    """引数の定義。"""
    p = argparse.ArgumentParser(prog="nvme-bench", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="suite を実行して runs/<label>/ に保存する")
    r.add_argument("--config", default=str(REPO / "configs" / "default.yaml"), help="設定ファイル (既定: configs/default.yaml)")
    r.add_argument("--label", required=True, help="結果の保存先 runs/<label>/ の名前 (例: single, raid0)")
    r.add_argument("--suite", required=True, help="設定の suites のキー (cdm / concurrent / sustained / coldread)")
    r.add_argument("--target", action="append", required=True, help="設定の targets のキー。複数指定可")
    r.add_argument("--only", action="append", help="test 名に含まれる文字列で絞る (複数指定可)")
    r.add_argument("--allow-destroy", action="append", metavar="DEV", help="書き込みを許す生デバイス (例: /dev/nvme0n1)。中身は消える")
    r.add_argument("--no-precondition", action="store_true", help="計測範囲の書き埋め・計測用ファイルの作り直しを省く")
    r.add_argument("--no-env", action="store_true", help="env.md (計測環境) を記録しない")
    r.add_argument("--log", help="ログファイル (既定: runs/<label>/run.log)")
    r.add_argument("--runtime", type=int, help="1回の計測時間 (秒)。設定の defaults を上書き")
    r.add_argument("--ramp-time", type=int, help="助走時間 (秒)")
    r.add_argument("--repeats", type=int, help="繰り返し回数")
    r.add_argument("--size", help="計測範囲 (例: 64g)")
    r.add_argument("--cooldown", type=float, help="計測間の待ち時間 (秒)")
    r.set_defaults(func=run_suite)

    c = sub.add_parser("compare", help="複数の runs/<label>/ を並べて比較する")
    c.add_argument("runs", nargs="+", help="runs/<label> のディレクトリ (1つ目が倍率の基準)")
    c.add_argument("--suite", help="この suite だけを表示する")
    c.add_argument("--all-runs", action="store_true", help="同じラベルでやり直した計測も、前回までの分を含めて集計する (既定: 最後の実行だけ)")
    c.set_defaults(func=lambda a: show_compare([Path(x) for x in a.runs], a.suite, a.all_runs))
    return p


def main() -> None:
    """エントリポイント。"""
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
