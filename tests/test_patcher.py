"""修字逻辑的单元测试。"""
import hashlib

import pytest

from app.patcher import PatchFailure, patch_font, verify_patch
from app.psf2 import GLYPH_COUNT, Psf2Font


def bm(tag: str, i: int) -> bytes:
    return hashlib.sha256(f"{tag}-{i}".encode()).digest()


def make_base() -> Psf2Font:
    chars = [chr(0x4E00 + i) for i in range(GLYPH_COUNT)]
    return Psf2Font(bitmaps=[bm("base", i) for i in range(GLYPH_COUNT)],
                    pos_chars=[[c] for c in chars])


def make_patch() -> Psf2Font:
    chars = [chr(0x4E00 + i) for i in range(32)] + [chr(0x6000 + i) for i in range(224)]
    return Psf2Font(bitmaps=[bm("patch", i) for i in range(GLYPH_COUNT)],
                    pos_chars=[[c] for c in chars])


def make_shared_base() -> Psf2Font:
    """若干字位点阵重复的底库：10–13 同点阵、20–21 同点阵。"""
    chars = [chr(0x4E00 + i) for i in range(GLYPH_COUNT)]
    bitmaps = [bm("shared", i) for i in range(GLYPH_COUNT)]
    for p in (11, 12, 13):
        bitmaps[p] = bitmaps[10]
    bitmaps[21] = bitmaps[20]
    return Psf2Font(bitmaps=bitmaps, pos_chars=[[c] for c in chars])


def make_base_with_hole() -> Psf2Font:
    """255 个字符的底库：255 号字位为空位。"""
    chars = [chr(0x4E00 + i) for i in range(GLYPH_COUNT - 1)]
    return Psf2Font(
        bitmaps=[bm("base", i) for i in range(GLYPH_COUNT)],
        pos_chars=[[c] for c in chars] + [[]],
    )


def ch(i: int) -> str:
    return chr(0x4E00 + i)


class TestBasicReplace:
    def test_replace_keeps_positions_and_bitmaps(self):
        base, patch = make_base(), make_patch()
        targets = [ch(0), ch(1), ch(2), ch(3)]
        result = patch_font(base, patch, targets, set())
        out = Psf2Font.parse(result.font_bytes)

        assert result.replaced == 4
        assert result.moved == 0            # 换字后仍留在原字位
        assert result.free_positions == 0
        for i, c in enumerate(targets):
            assert out.char_pos[c] == i                     # 字位不变
            assert out.bitmaps[i] == patch.bitmaps[i]       # 点阵来自补字库
        for i in range(4, GLYPH_COUNT):                     # 其余字照旧
            assert out.bitmaps[i] == base.bitmaps[i]
            assert out.char_pos[ch(i)] == i

    def test_verify_passes(self):
        base, patch = make_base(), make_patch()
        targets = {ch(0), ch(5), ch(9)}
        result = patch_font(base, patch, sorted(targets), set())
        assert verify_patch(result.font_bytes, base, patch, targets, set()) == []

    def test_deterministic(self):
        base, patch = make_base(), make_patch()
        targets = [ch(1), ch(7), ch(30)]
        r1 = patch_font(base, patch, targets, {3, 100})
        r2 = patch_font(base, patch, targets, {3, 100})
        assert r1.font_bytes == r2.font_bytes


class TestLockedPositions:
    def test_locked_untouched(self):
        base, patch = make_base(), make_patch()
        locked = {0, 1, 200}
        result = patch_font(base, patch, [ch(9), ch(10)], locked)
        out = Psf2Font.parse(result.font_bytes)
        for p in locked:
            assert out.bitmaps[p] == base.bitmaps[p]   # 锁定字位点阵原样
            assert out.char_pos[ch(p)] == p            # 未换字的字符仍在原字位

    def test_replaced_char_leaves_locked_position(self):
        base, patch = make_base_with_hole(), make_patch()
        # 换 ch(5)，同时锁定它所在的 5 号字位：字符迁往空位，锁定字位点阵原样保留
        result = patch_font(base, patch, [ch(5)], {5})
        out = Psf2Font.parse(result.font_bytes)

        assert out.bitmaps[5] == base.bitmaps[5]                  # 锁定字位点阵未动
        new_pos = out.char_pos[ch(5)]
        assert new_pos != 5                                       # 字符迁出
        assert out.bitmaps[new_pos] == patch.bitmaps[5]           # 新点阵正确
        assert result.moved == 1
        assert result.free_positions == 1                         # 5 号字位成为空位
        assert verify_patch(result.font_bytes, base, patch, {ch(5)}, {5}) == []

    def test_locked_position_bitmap_match_stays(self):
        base, patch = make_base(), make_patch()
        # 构造：补字库里 ch(5) 的点阵与底库相同 → 即使锁定 5 号字位也不用迁出
        patch_bitmaps = [bm("patch", i) for i in range(GLYPH_COUNT)]
        patch_bitmaps[5] = base.bitmaps[5]
        patch2 = Psf2Font(bitmaps=patch_bitmaps, pos_chars=patch.pos_chars)
        result = patch_font(base, patch2, [ch(5)], {5})
        out = Psf2Font.parse(result.font_bytes)
        assert out.char_pos[ch(5)] == 5
        assert result.moved == 0


class TestSharing:
    def test_duplicate_bitmaps_share_position(self):
        base, patch = make_shared_base(), make_patch()
        result = patch_font(base, patch, [ch(0)], set())
        out = Psf2Font.parse(result.font_bytes)

        # 10–13 共用 10 号字位，20–21 共用 20 号字位 → 腾出 4 个空位
        assert result.free_positions == 4
        assert result.shared_positions == 2
        for p in (10, 11, 12, 13):
            assert out.char_pos[ch(p)] == 10
        for p in (20, 21):
            assert out.char_pos[ch(p)] == 20
        assert out.bitmaps[10] == base.bitmaps[10]
        assert out.bitmaps[20] == base.bitmaps[20]
        assert verify_patch(result.font_bytes, base, patch, {ch(0)}, set()) == []

    def test_sharing_makes_room(self):
        """锁 4 个字位后只有共用字位才腾得出位置：shared 底库应成功。"""
        base, patch = make_shared_base(), make_patch()
        locked = {250, 251, 252, 253}
        result = patch_font(base, patch, [ch(0), ch(1)], locked)
        out = Psf2Font.parse(result.font_bytes)
        for p in locked:
            assert out.bitmaps[p] == base.bitmaps[p]
        assert verify_patch(result.font_bytes, base, patch, {ch(0), ch(1)}, locked) == []


class TestFailures:
    def test_missing_in_patch(self):
        base, patch = make_base(), make_patch()
        with pytest.raises(PatchFailure) as excinfo:
            patch_font(base, patch, [ch(100)], set())  # 补字库没有 U+4E64
        assert excinfo.value.category == "缺字"
        assert "补字库" in excinfo.value.detail and "U+4E64" in excinfo.value.detail

    def test_missing_in_base(self):
        base, patch = make_base(), make_patch()
        with pytest.raises(PatchFailure) as excinfo:
            patch_font(base, patch, [ch(0), "驫"], set())  # 底库没有“驫”
        assert excinfo.value.category == "缺字"
        assert "底库" in excinfo.value.detail and "驫" in excinfo.value.detail

    def test_does_not_fit(self):
        base, patch = make_base(), make_patch()
        # 底库 256 个字位全满且点阵两两不同；锁定 ch(9) 所在的 9 号字位并换 ch(9)，
        # 新点阵无处安置 → 装不下
        with pytest.raises(PatchFailure) as excinfo:
            patch_font(base, patch, [ch(9)], {9})
        assert excinfo.value.category == "装不下"
        assert "256" in excinfo.value.detail and "255" in excinfo.value.detail

    def test_bad_locked_position(self):
        base, patch = make_base(), make_patch()
        with pytest.raises(PatchFailure) as excinfo:
            patch_font(base, patch, [ch(0)], {256})
        assert excinfo.value.category == "输入无效"


class TestReuseAsBase:
    def test_output_can_be_base_again(self):
        """成品可再作底库：两轮修补后按字位、按字符读回都符合第二轮修补。"""
        base, patch = make_base(), make_patch()
        first_targets = {ch(0), ch(1), ch(2), ch(3)}
        r1 = patch_font(base, patch, sorted(first_targets), {200})

        base2 = Psf2Font.parse(r1.font_bytes)   # 成品再作底库
        second_targets = {ch(4), ch(5)}
        r2 = patch_font(base2, patch, sorted(second_targets), {200, 201})
        out = Psf2Font.parse(r2.font_bytes)

        # 第二轮的校验
        assert verify_patch(r2.font_bytes, base2, patch, second_targets, {200, 201}) == []
        # 第一轮换过的字在第二轮未再指定 → 保持第一轮的点阵
        for c in first_targets:
            pos = out.char_pos[c]
            assert out.bitmaps[pos] == patch.bitmaps[patch.char_pos[c]]
        # 第二轮换过的字用补字库点阵
        for c in second_targets:
            pos = out.char_pos[c]
            assert out.bitmaps[pos] == patch.bitmaps[patch.char_pos[c]]
        # 锁定字位两轮都原样
        assert out.bitmaps[200] == base.bitmaps[200]
        assert out.bitmaps[201] == base.bitmaps[201]
