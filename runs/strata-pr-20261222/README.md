# Strata: expert arena load with O_DIRECT on Linux (2026-12-22)

- A = main `dcdffb052c29d7268b7ada8e3e761ba32f438170`, B = `d9bec4e3cb3bca18044e5758991701b02e702ff0` (A + one commit)
- Ryzen 9 9950X3D, 96 GB DDR5-5600, RTX 4090 24 GB (`GPU=0`), Ubuntu 26.04, kernel 7.0.0-48, btrfs RAID0 over 3x Crucial T500 2 TB (PCIe 4.0 x4)
- Qwen3.8-Flash-Next IQ3_S, `CONTEXT=64k TUNE=skip VISION=off`. The GGUF's page cache is dropped (`posix_fadvise(DONTNEED)`) before every start.
- Images: `tools/docker/Dockerfile.src` with `CUDA_ARCHITECTURES=89 BUILD_VISION=0 BUILD_HY4=0 BUILD_INKLING=0`, plus the `$ORIGIN` RPATH flags locally (Niko1221/Strata#7894).
- Run: `scripts/strata-pr-abba.sh <image A> <image B> <out>`. Other services on the machine kept running (GPU 1 only).

| `STRATA_UNBUFFERED_LOAD=1`, order ABBA ABBA | A (main) | B (PR) |
|---|---|---|
| expert load, GiB/s | 3.56 3.52 3.54 3.70 | 8.47 8.80 8.88 8.93 |
| `docker run` to `/health` 200, s | 30.2 27.5 28.0 27.4 | 33.6 20.7 19.7 19.7 |
| decode, 512 tokens, tok/s | 116.0 108.5 106.4 117.4 | 114.0 114.1 112.7 109.7 |
| prefill, 7.8K tokens, tok/s | 2420 2417 2423 2393 | 2421 2419 2421 2422 |

| variable not set, order ABBA | A (main) | B (PR) |
|---|---|---|
| expert load, GiB/s | 4.28 3.87 | 4.07 4.37 |
| ready, s | 25.7 26.2 | 25.5 24.8 |

- `STRATA_VERIFY_ARENA=1`: checksum `8ae1446c68dc969b` for A (buffered), B (O_DIRECT) and B with O_DIRECT refused (`scripts/refuse_o_direct.c`).
- `abba.tsv` has the raw lines; an engine log is appended to by each start, so the last `loaded` line belongs to that run. The first `fallback-pr` attempt failed because the shim also refused the n-gram shard, which `DirectFile` requires O_DIRECT for on main too; the shim was narrowed to the expert shard.
