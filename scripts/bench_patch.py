#!/usr/bin/env python3
"""同机两路（原实现 vs 加速实现）字位分配的 cProfile 定位与耗时对比。

用法（仓库根目录）：

    .venv/bin/python scripts/bench_patch.py            # 本机虚拟环境
    python scripts/bench_patch.py                      # 容器内 /srv

产物：

- reports/cprofile_legacy.txt / reports/cprofile_fast.txt：cProfile 热点报告
- reports/bench_results.json：逐次耗时、加速比、字节一致性与 SHA-256

基准参数与网页试用一致：samples/aliases.psf2（20000 个别名共用 0 号字位）
+ samples/patch.psf2，要换字符“一”(U+4E00，位于别名库 1 号字位)，不锁定字位。
"""
from __future__ import annotations

import cProfile
import hashlib
import io
import json
import pstats
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.patcher import (  # noqa: E402
    IMPL_FAST,
    IMPL_LEGACY,
    patch_font_fast,
    patch_font_legacy,
)
from app.psf2 import Psf2Font  # noqa: E402

SAMPLES = ROOT / "samples"
REPORTS = ROOT / "reports"
ALIAS = SAMPLES / "aliases.psf2"
PATCH = SAMPLES / "patch.psf2"
CHARS = ["一"]  # U+4E00


def profile_run(fn, base, patch, out_path: Path) -> tuple[float, object]:
    pr = cProfile.Profile()
    t0 = time.perf_counter()
    pr.enable()
    result = fn(base, patch, CHARS, set())
    pr.disable()
    elapsed = time.perf_counter() - t0
    buf = io.StringIO()
    stats = pstats.Stats(pr, stream=buf).sort_stats("tottime")
    stats.print_stats(22)
    out_path.write_text(
        f"cProfile: {fn.__name__}  基准={ALIAS.name} N=20000 别名  "
        f"参数 chars={CHARS!r} locked=[]\n"
        f"墙钟耗时（含 cProfile 开销）：{elapsed:.3f}s\n\n{buf.getvalue()}",
        encoding="utf-8",
    )
    return elapsed, result


def timed_runs(fn, base, patch, runs: int) -> list[float]:
    times = []
    for _ in range(runs):
        t0 = time.perf_counter()
        result = fn(base, patch, CHARS, set())
        times.append(time.perf_counter() - t0)
    return times, result


def main() -> int:
    REPORTS.mkdir(exist_ok=True)
    base_b = ALIAS.read_bytes()
    patch_b = PATCH.read_bytes()
    t0 = time.perf_counter()
    base = Psf2Font.parse(base_b, name="aliases")
    patch = Psf2Font.parse(patch_b, name="patch")
    parse_seconds = time.perf_counter() - t0
    n_aliases = len(base.pos_chars[0])

    print(f"底库 {ALIAS.name}: {len(base_b)} 字节，0 号字位承载 {n_aliases} 个字符")
    print(f"补字库 {PATCH.name}: {len(patch_b)} 字节")
    print(f"解析耗时（一次性，不计入修补对比）：{parse_seconds * 1000:.1f} ms")

    # 1) cProfile 定位（各跑一次并落盘报告）
    print("\n== cProfile 原实现 ==")
    legacy_prof_t, legacy_prof_result = profile_run(
        patch_font_legacy, base, patch, REPORTS / "cprofile_legacy.txt"
    )
    print(f"  墙钟 {legacy_prof_t:.3f}s；热点报告 -> reports/cprofile_legacy.txt")

    print("== cProfile 加速实现 ==")
    fast_prof_t, fast_prof_result = profile_run(
        patch_font_fast, base, patch, REPORTS / "cprofile_fast.txt"
    )
    print(f"  墙钟 {fast_prof_t:.3f}s；热点报告 -> reports/cprofile_fast.txt")

    # 2) 无 profiler 的同机多路计时
    legacy_times, legacy_result = timed_runs(patch_font_legacy, base, patch, runs=3)
    fast_times, fast_result = timed_runs(patch_font_fast, base, patch, runs=7)

    legacy_bytes = legacy_result.font_bytes
    fast_bytes = fast_result.font_bytes
    byte_equal = legacy_bytes == fast_bytes
    sha = hashlib.sha256(fast_bytes).hexdigest()

    def stats_of(r):
        return {
            "replaced": r.replaced,
            "moved": r.moved,
            "free_positions": r.free_positions,
            "shared_positions": r.shared_positions,
            "locked": r.locked,
            "moves": [(m.char, m.old_pos, m.new_pos) for m in r.moves],
        }

    legacy_stats = stats_of(legacy_result)
    fast_stats = stats_of(fast_result)
    summary = {
        "benchmark": "samples/aliases.psf2 + samples/patch.psf2; chars=['一']; locked=[]",
        "alias_count_at_slot0": n_aliases,
        "machine": {
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "cpu_count": __import__("os").cpu_count(),
        },
        "parse_seconds_once": parse_seconds,
        "cprofile_wall_seconds": {IMPL_LEGACY: legacy_prof_t, IMPL_FAST: fast_prof_t},
        "timed_runs_seconds": {
            IMPL_LEGACY: {"runs": legacy_times, "min": min(legacy_times),
                          "median": statistics.median(legacy_times),
                          "mean": statistics.mean(legacy_times), "n": len(legacy_times)},
            IMPL_FAST: {"runs": fast_times, "min": min(fast_times),
                        "median": statistics.median(fast_times),
                        "mean": statistics.mean(fast_times), "n": len(fast_times)},
        },
        "speedup_median": statistics.median(legacy_times) / statistics.median(fast_times),
        "speedup_min": min(legacy_times) / min(fast_times),
        "byte_identical": byte_equal,
        "sha256_output": sha,
        "output_size": len(fast_bytes),
        "legacy_implementation_tag": legacy_result.implementation,
        "fast_implementation_tag": fast_result.implementation,
        "legacy_stats": legacy_stats,
        "fast_stats": fast_stats,
        "stats_equal_excluding_tag": legacy_stats == fast_stats,
    }
    (REPORTS / "bench_results.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n== 同机两路修补耗时（patch_font 全流程，含生成与回读校验） ==")
    print(f"原实现 legacy : min {min(legacy_times)*1000:8.1f} ms | "
          f"median {statistics.median(legacy_times)*1000:8.1f} ms | "
          f"mean {statistics.mean(legacy_times)*1000:8.1f} ms（{len(legacy_times)} 次）")
    print(f"加速 fast     : min {min(fast_times)*1000:8.1f} ms | "
          f"median {statistics.median(fast_times)*1000:8.1f} ms | "
          f"mean {statistics.mean(fast_times)*1000:8.1f} ms（{len(fast_times)} 次）")
    print(f"加速比（中位）：{summary['speedup_median']:.1f}×　（最快口径 {summary['speedup_min']:.1f}×）")
    print(f"逐字节相同：{byte_equal}；统计一致（不含实现标记）：{summary['stats_equal_excluding_tag']}；SHA-256 {sha}")
    print("结果已写入 reports/bench_results.json")

    if not byte_equal or not summary["stats_equal_excluding_tag"]:
        print("!! 加速与原实现产出不一致，基准失败", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
