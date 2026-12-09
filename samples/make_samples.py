#!/usr/bin/env python3
"""生成演示与测试用样库（确定性输出，可随时重新生成）。

- base.psf2      底库样例：U+4E00–U+4EFF 共 256 字，点阵两两不同
- patch.psf2     补字库样例：前 32 字位为 U+4E00–U+4E1F 的新点阵，其余为填充字
- shared.psf2    共享字位样例：若干字位点阵重复（10–13 同一组、20–21 同一组），
                 修补时相同点阵可共用字位，腾出空位
- aliases.psf2   大量别名样例：ALIAS_COUNT 个 CJK 扩展 B 区字符（U+20000 起）
                 全部映射到 0 号字位、共用同一点阵；1–255 号字位为 U+4E00–U+4EFF。
                 用于复现“大量字符共用一个字位”时原字位分配的 O(N²) 变慢，
                 也是加速前后逐字节比对的基准样库（文件约 107 KiB，可经网页上传）
- truncated.psf2 截断样例：点阵数据中途被截断，用于验证拒收
- badmagic.psf2  坏魔数样例：魔数被改写，用于验证拒收
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.psf2 import GLYPH_COUNT, Psf2Font  # noqa: E402

OUT = Path(__file__).resolve().parent

ALIAS_COUNT = 20000       # 0 号字位上的别名数量（约 2 万）
ALIAS_START = 0x20000     # CJK 扩展 B 区起点（每字 UTF-8 4 字节，均为单字符映射）


def bitmap(tag: str, index: int) -> bytes:
    return hashlib.sha256(f"{tag}-{index}".encode()).digest()


def make_base() -> bytes:
    chars = [chr(0x4E00 + i) for i in range(GLYPH_COUNT)]
    bitmaps = [bitmap("base", i) for i in range(GLYPH_COUNT)]
    assert len(set(bitmaps)) == GLYPH_COUNT
    return Psf2Font(bitmaps=bitmaps, pos_chars=[[c] for c in chars]).build()


def make_patch() -> bytes:
    chars = [chr(0x4E00 + i) for i in range(32)] + [chr(0x6000 + i) for i in range(224)]
    bitmaps = [bitmap("patch", i) for i in range(GLYPH_COUNT)]
    assert len(set(bitmaps)) == GLYPH_COUNT
    return Psf2Font(bitmaps=bitmaps, pos_chars=[[c] for c in chars]).build()


def make_shared() -> bytes:
    chars = [chr(0x4E00 + i) for i in range(GLYPH_COUNT)]
    bitmaps = [bitmap("shared", i) for i in range(GLYPH_COUNT)]
    # 10、11、12、13 号字位点阵相同；20、21 号字位点阵相同 → 可腾出 4 个字位
    for p in (11, 12, 13):
        bitmaps[p] = bitmaps[10]
    bitmaps[21] = bitmaps[20]
    return Psf2Font(bitmaps=bitmaps, pos_chars=[[c] for c in chars]).build()


def make_aliases() -> bytes:
    """0 号字位承载 ALIAS_COUNT 个别名（同一点阵），1..255 号字位各一个 CJK 字。"""
    aliases = [chr(ALIAS_START + i) for i in range(ALIAS_COUNT)]
    assert len(set(aliases)) == ALIAS_COUNT
    shared_bmp = bitmap("aliases-shared", 0)
    bitmaps = [shared_bmp] + [bitmap("aliases-other", i) for i in range(GLYPH_COUNT - 1)]
    assert len(set(bitmaps)) == GLYPH_COUNT  # 0 号与其余 255 个点阵两两不同
    pos_chars = [aliases] + [[chr(0x4E00 + i)] for i in range(GLYPH_COUNT - 1)]
    assert len(pos_chars) == GLYPH_COUNT
    return Psf2Font(bitmaps=bitmaps, pos_chars=pos_chars).build()


def main() -> None:
    base = make_base()
    patch = make_patch()
    shared = make_shared()
    aliases = make_aliases()

    (OUT / "base.psf2").write_bytes(base)
    (OUT / "patch.psf2").write_bytes(patch)
    (OUT / "shared.psf2").write_bytes(shared)
    (OUT / "aliases.psf2").write_bytes(aliases)
    # 截断样例：文件在点阵数据中途被切断
    (OUT / "truncated.psf2").write_bytes(base[: 32 + 100 * 32 + 7])
    # 坏魔数样例
    (OUT / "badmagic.psf2").write_bytes(b"DEAD" + base[4:])

    for name in ("base.psf2", "patch.psf2", "shared.psf2", "aliases.psf2",
                 "truncated.psf2", "badmagic.psf2"):
        print(f"{name}: {(OUT / name).stat().st_size} 字节")


if __name__ == "__main__":
    main()
