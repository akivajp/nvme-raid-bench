#!/usr/bin/env bash
# Strata の PR 用 ABBA 計測: main (A) と変更版 (B) のイメージを交互に起動し、エキスパートの読み込み速度・起動時間・
# decode / prefill (llm-bench) を比べる。どちらも STRATA_UNBUFFERED_LOAD=1。続けて既定 (環境変数なし) と、アリーナのチェックサムも測る。
# 起動のたびに posix_fadvise DONTNEED で GGUF のページキャッシュだけを捨てる。GPU0 を使う (先に GPU を空けておくこと)。
# 環境変数 ONLY=fallback で、最後の O_DIRECT 拒否の確認だけを実行する。
# usage: strata-pr-abba.sh <main のイメージ> <変更版のイメージ> <結果ディレクトリ>
set -euo pipefail
case "${1:-}" in -h|--help|"") sed -n '2,6p' "$0"; exit 0 ;; esac
BASE=$1 CAND=$2 OUT=$3
NAME=llmb-strata-pr
PORT=18084
KEY=bench-local-key-0123456789
DATA="${HOME}/llm-lab/strata/docker-data-pr2"
GGUF="${HOME}/llm-lab/gguf/Qwen3.8-Flash-Next-GSQ-RCO/IQ3_S"
BENCH="${LOCAL_LLM_BENCH:-${HOME}/ghq/github.com/akivajp/local-llm-bench}"
mkdir -p "$OUT" "$DATA"

drop() { python3 -c 'import os,sys
for f in sys.argv[1:]:
    fd=os.open(f,os.O_RDONLY); os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED); os.close(fd)' "$GGUF"/*.gguf; }
down() { docker stop -t 120 "$NAME" >/dev/null 2>&1 || true; docker rm -f "$NAME" >/dev/null 2>&1 || true; }

# $1 = ラベル、$2 = イメージ、$3 = bench なら速度も測る、残り = コンテナの環境変数
one() {
  local label=$1 img=$2 mode=$3; shift 3
  local envs=() kv; for kv in "$@"; do envs+=(-e "$kv"); done
  down; sync; drop
  local t0; t0=$(date +%s.%N)
  docker run -d --name "$NAME" --gpus all --ipc=host --ulimit memlock=-1 --shm-size 2g --stop-timeout 120 \
    -v "$DATA:/data" -v "$GGUF:/gguf:ro" -v "${HOME}/llm-lab/strata/refuse_o_direct.so:/refuse.so:ro" -e MODEL=IQ3_S -e FAMILY=qwen -e MODEL_PATH=/gguf -e GPU=0 -e VISION=off \
    -e CONTEXT=64k -e TUNE=skip -e API_KEY=$KEY "${envs[@]}" -p 127.0.0.1:$PORT:8080 "$img" >/dev/null
  # 起動に失敗したら待ち続けずに打ち切る
  local i
  for i in $(seq 1 2400); do
    curl -fs -m 2 http://127.0.0.1:$PORT/health >/dev/null 2>&1 && break
    [[ "$(docker inspect -f '{{.State.Running}}' "$NAME")" == true ]] || { docker logs "$NAME" >"$OUT/$label.docker.log" 2>&1; echo "FAILED $label"; down; return 1; }
    sleep 0.5
  done
  local ready; ready=$(echo "$(date +%s.%N)-$t0" | bc)
  if [[ "$mode" == bench ]]; then
    (cd "$BENCH" && uv run llm-bench run --label "$label" --out-dir "$OUT/llm-bench" --base-url http://127.0.0.1:$PORT \
      --api-key $KEY --scenarios short,ctx8k --warmup 1 --repeats 2 --note "$img $*") >"$OUT/$label.bench.log" 2>&1 || echo "bench error: $label"
  fi
  # エンジンのログは追記なので、この起動の分だけ (最後の行) を取る
  docker exec "$NAME" cat /data/state/strata/launch/docker.engine.log >"$OUT/$label.engine.log" 2>/dev/null || true
  local eng; eng=$(grep -hE "O_DIRECT refused|expert arena read|loaded [0-9.]+ GiB at|arena checksum" "$OUT/$label.engine.log" | tail -4 | tr '\n' '|')
  printf '%s\t%s\t%.1f\t%s\n' "$(date '+%F %T')" "$label" "$ready" "$eng" | tee -a "$OUT/abba.tsv"
  down
}
trap down EXIT
U=STRATA_UNBUFFERED_LOAD=1
if [[ "${ONLY:-}" != fallback ]]; then
one setup-base "$BASE" none            # 1回目は設定の作成やダウンロードを含むので捨てる
one setup-cand "$CAND" none
n=0
for x in A B B A A B B A; do
  n=$((n+1))
  if [[ $x == A ]]; then one "u1-$n-A-main" "$BASE" bench $U; else one "u1-$n-B-pr" "$CAND" bench $U; fi
done
n=0
for x in A B B A; do                   # 既定 (環境変数なし) が変わらないことの確認
  n=$((n+1))
  if [[ $x == A ]]; then one "def-$n-A-main" "$BASE" none; else one "def-$n-B-pr" "$CAND" none; fi
done
one verify-main "$BASE" none STRATA_VERIFY_ARENA=1
one verify-pr "$CAND" none $U STRATA_VERIFY_ARENA=1
fi
# O_DIRECT を拒否された場合に、キャッシュ経由の読み込みへ切り替わること (scripts/refuse_o_direct.c)
one fallback-pr "$CAND" none $U STRATA_VERIFY_ARENA=1 LD_PRELOAD=/refuse.so
