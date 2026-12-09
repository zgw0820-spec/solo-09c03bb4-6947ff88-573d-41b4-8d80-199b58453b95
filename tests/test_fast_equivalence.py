"""加速实现与原实现的逐字节等价性测试（含随机别名布局对拍）。

要求：同样的上传与修补参数，两套实现产出的 PSF2 必须逐字节相同，
统计/改位明细一致；拒收时分类与明细文本也必须完全一致。
"""
from __future__ import annotations

import hashlib
import random
from pathlib import Path

import pytest

from app.patcher import (
    IMPL_FAST,
    IMPL_LEGACY,
    PatchFailure,
    patch_font,
    patch_font_fast,
    patch_font_legacy,
)
from app.psf2 import GLYPH_COUNT, Psf2Font

SAMPLES = Path(__file__).resolve().parent.parent / "samples"

# 可供随机布局使用的码位池：BMP 常用区 + 扩展 B 区（4 字节 UTF-8）
CHAR_POOL = [chr(0x4E00 + i) for i in range(0x200)] + [
    chr(0x20000 + i) for i in range(0x400)
]


def rnd_bitmap(rng: random.Random, tag: int, i: int) -> bytes:
    return hashlib.sha256(f"fuzz-{tag}-{i}-{rng.randrange(1 << 30)}".encode()).digest()


def build_font(rng: random.Random, tag: int, char_groups: list[list[str]],
               bitmap_for_slot: list[bytes] | None = None) -> Psf2Font:
    """char_groups[p] 是映射到 p 号字位的字符列表（允许别名共用）。"""
    assert len(char_groups) == GLYPH_COUNT
    bitmaps = bitmap_for_slot or [rnd_bitmap(rng, tag, p) for p in range(GLYPH_COUNT)]
    return Psf2Font(bitmaps=bitmaps, pos_chars=[list(g) for g in char_groups])


def random_base(rng: random.Random, max_alias: int) -> tuple[Psf2Font, list[str]]:
    """随机生成底库：部分字位承载多个别名，其余字位单字或空位。"""
    pool = list(CHAR_POOL)
    rng.shuffle(pool)
    groups: list[list[str]] = [[] for _ in range(GLYPH_COUNT)]
    used: set[str] = set()
    # 先随机挑若干字位放“别名组”
    alias_slots = rng.sample(range(GLYPH_COUNT), rng.randint(1, 12))
    cursor = 0
    for p in alias_slots:
        n = rng.randint(2, max_alias)
        members = [c for c in pool[cursor:cursor + n]]
        cursor += n
        groups[p] = members
        used.update(members)
    # 其余字位随机放 0~1 个单字
    for p in range(GLYPH_COUNT):
        if groups[p]:
            continue
        if rng.random() < 0.9:
            while cursor < len(pool) and pool[cursor] in used:
                cursor += 1
            if cursor < len(pool):
                groups[p] = [pool[cursor]]
                used.add(pool[cursor])
                cursor += 1
    return build_font(rng, 1, groups), sorted(used)


def build_patch_for(rng: random.Random, tag: int, chars: list[str]) -> Psf2Font:
    """补字库：把给定字符放到随机字位（尽量分散），点阵随机。"""
    groups: list[list[str]] = [[] for _ in range(GLYPH_COUNT)]
    slots = list(range(GLYPH_COUNT))
    rng.shuffle(slots)
    # 每字一个字位；字符数 ≤ 256（对拍用例规模受控）
    for ch, p in zip(chars[:GLYPH_COUNT], slots):
        groups[p] = [ch]
    return build_font(rng, tag, groups)


def assert_same_result(r_legacy, r_fast):
    assert r_fast.font_bytes == r_legacy.font_bytes
    assert r_fast.replaced == r_legacy.replaced
    assert r_fast.moved == r_legacy.moved
    assert r_fast.free_positions == r_legacy.free_positions
    assert r_fast.shared_positions == r_legacy.shared_positions
    assert r_fast.locked == r_legacy.locked
    assert [(m.char, m.old_pos, m.new_pos) for m in r_fast.moves] == [
        (m.char, m.old_pos, m.new_pos) for m in r_legacy.moves
    ]
    assert r_legacy.implementation == IMPL_LEGACY
    assert r_fast.implementation == IMPL_FAST


def assert_same_failure(fn_legacy, fn_fast, *args):
    with pytest.raises(PatchFailure) as le:
        fn_legacy(*args)
    with pytest.raises(PatchFailure) as fe:
        fn_fast(*args)
    assert (le.value.category, le.value.detail) == (fe.value.category, fe.value.detail)
    return le.value


class TestShippedAliasSample:
    def test_alias_sample_exists_and_parseable(self):
        data = (SAMPLES / "aliases.psf2").read_bytes()
        font = Psf2Font.parse(data, name="aliases")
        assert len(font.pos_chars[0]) == 20000
        assert len(font.char_pos) == 20000 + 255
        assert len(data) <= 1 << 20  # 网页 1 MiB 上传上限内

    def test_alias_sample_byte_identical_and_faster(self):
        base = Psf2Font.parse((SAMPLES / "aliases.psf2").read_bytes())
        patch = Psf2Font.parse((SAMPLES / "patch.psf2").read_bytes())
        import time

        t0 = time.perf_counter()
        rl = patch_font_legacy(base, patch, ["一"], set())
        t_legacy = time.perf_counter() - t0
        t0 = time.perf_counter()
        rf = patch_font_fast(base, patch, ["一"], set())
        t_fast = time.perf_counter() - t0
        assert_same_result(rl, rf)
        assert t_fast < t_legacy  # 70× 量级的差距，宽松断言即可
        # 成品仍可回读且校验通过
        from app.patcher import verify_patch

        assert verify_patch(rf.font_bytes, base, patch, {"一"}, set()) == []


class TestRandomDifferential:
    @pytest.mark.parametrize("seed", range(24))
    def test_random_layouts_byte_identical(self, seed):
        rng = random.Random(20261209 + seed)
        base, all_chars = random_base(rng, max_alias=120)
        # 选若干目标字符（底库中存在）；补字库覆盖它们
        targets = rng.sample(all_chars, min(rng.randint(1, 8), len(all_chars)))
        patch = build_patch_for(rng, seed + 100, targets)
        locked = set(rng.sample(range(GLYPH_COUNT), rng.randint(0, 6)))

        rl = patch_font_legacy(base, patch, targets, locked)
        rf = patch_font_fast(base, patch, targets, locked)
        assert_same_result(rl, rf)

        # 入口分发器默认 fast，显式 legacy 也应一致
        rd = patch_font(base, patch, targets, locked)
        assert rd.font_bytes == rl.font_bytes
        rl2 = patch_font(base, patch, targets, locked, implementation=IMPL_LEGACY)
        assert rl2.font_bytes == rl.font_bytes

    @pytest.mark.parametrize("seed", range(6))
    def test_large_alias_groups_byte_identical(self, seed):
        """每组别名规模更大的随机布局（仍远小于交付样库，保证测试速度）。"""
        rng = random.Random(777 + seed)
        base, all_chars = random_base(rng, max_alias=2500)
        targets = rng.sample(all_chars, min(4, len(all_chars)))
        patch = build_patch_for(rng, 900 + seed, targets)
        locked = set()
        rl = patch_font_legacy(base, patch, targets, locked)
        rf = patch_font_fast(base, patch, targets, locked)
        assert_same_result(rl, rf)


class TestFailureParity:
    def test_bad_locked_range_identical(self):
        base = Psf2Font.parse((SAMPLES / "base.psf2").read_bytes())
        patch = Psf2Font.parse((SAMPLES / "patch.psf2").read_bytes())
        err = assert_same_failure(
            patch_font_legacy, patch_font_fast, base, patch, ["一"], {256}
        )
        assert err.category == "输入无效" and "256" in err.detail

    def test_missing_chars_identical(self):
        base = Psf2Font.parse((SAMPLES / "base.psf2").read_bytes())
        patch = Psf2Font.parse((SAMPLES / "patch.psf2").read_bytes())
        err = assert_same_failure(
            patch_font_legacy, patch_font_fast, base, patch, ["一", "龘"], set()
        )
        assert err.category == "缺字" and "龘" in err.detail

    def test_does_not_fit_identical(self):
        base = Psf2Font.parse((SAMPLES / "base.psf2").read_bytes())
        patch = Psf2Font.parse((SAMPLES / "patch.psf2").read_bytes())
        err = assert_same_failure(
            patch_font_legacy, patch_font_fast, base, patch, ["丁"], {1}
        )
        assert err.category == "装不下"
        assert "256" in err.detail and "255" in err.detail

    def test_unknown_implementation_rejected(self):
        base = Psf2Font.parse((SAMPLES / "base.psf2").read_bytes())
        patch = Psf2Font.parse((SAMPLES / "patch.psf2").read_bytes())
        with pytest.raises(PatchFailure) as exc:
            patch_font(base, patch, ["一"], set(), implementation="turbo")
        assert exc.value.category == "输入无效"
