"""修字逻辑：把底库中选中字符的点阵换成补字库里的点阵。

规则：
- 选中字符换用补字库点阵，其余字符点阵照旧；
- 锁定字位的点阵原样保留（旧工具按字位画图标，不能动）；
  仍映射到锁定字位、且期望点阵恰好等于该字位点阵的字符留在原位；
  被换字的字符若新点阵与锁定字位点阵不同，则迁出锁定字位；
- 相同点阵的字符共用同一个字位，腾出的字位成为空位；
- 组数超过可用字位数则报“装不下”。

提供两套字位分配实现，产出必须逐字节相同、拒收原因也必须一致：

- :func:`patch_font_legacy` —— 最初的实现（列表成员判断 + 线性扫描），
  作为网页“退回原实现”的回退路径，逻辑保持原样；
- :func:`patch_font_fast` —— 加速实现：成员集合 O(1) 判断、
  原字位计数一次成型、存活字位有序扫描，分配决策与原实现完全一致。

``patch_font`` 是按 ``implementation`` 选择的入口，默认走加速实现。
"""
from __future__ import annotations

from dataclasses import dataclass

from .psf2 import GLYPH_COUNT, FontFormatError, Psf2Font

IMPL_FAST = "fast"        # 加速字位分配
IMPL_LEGACY = "legacy"    # 原实现（回退）

IMPLEMENTATION_LABELS = {
    IMPL_FAST: "加速字位分配（fast）",
    IMPL_LEGACY: "原始字位分配（legacy）",
}


class PatchFailure(Exception):
    """修补失败。category 为中文分类：缺字 / 装不下 / 输入无效 / 内部校验失败。"""

    def __init__(self, category: str, detail: str):
        self.category = category
        self.detail = detail
        super().__init__(f"{category}: {detail}")


@dataclass
class Move:
    char: str
    old_pos: int
    new_pos: int


@dataclass
class PatchResult:
    font_bytes: bytes
    replaced: int          # 换字字符数
    moved: int             # 改位字符数（最终字位与原字位不同的字符数）
    free_positions: int    # 空位数（没有字符映射的字位）
    shared_positions: int  # 共用字位数（承载两个及以上字符的字位）
    locked: list[int]      # 锁定字位
    moves: list[Move]      # 改位明细
    implementation: str = IMPL_FAST  # 实际交付所用的分配实现


def patch_font(
    base: Psf2Font,
    patch: Psf2Font,
    chars: list[str],
    locked: set[int],
    implementation: str = IMPL_FAST,
) -> PatchResult:
    """按 ``implementation`` 选择字位分配实现（默认加速）。"""
    if implementation == IMPL_LEGACY:
        return patch_font_legacy(base, patch, chars, locked)
    if implementation == IMPL_FAST:
        return patch_font_fast(base, patch, chars, locked)
    raise PatchFailure("输入无效", f"未知的修补实现：{implementation!r}（只支持 {IMPL_FAST}/{IMPL_LEGACY}）")


# ================================================================== 原实现
def patch_font_legacy(
    base: Psf2Font, patch: Psf2Font, chars: list[str], locked: set[int]
) -> PatchResult:
    targets = list(dict.fromkeys(chars))  # 去重保序
    for p in locked:
        if p < 0 or p >= GLYPH_COUNT:
            raise PatchFailure("输入无效", f"锁定字位 {p} 超出 0~{GLYPH_COUNT - 1} 范围")

    missing_patch = [c for c in targets if c not in patch.char_pos]
    missing_base = [c for c in targets if c not in base.char_pos]
    if missing_patch or missing_base:
        parts = []
        if missing_patch:
            parts.append(
                "补字库缺少字符：" + "、".join(_label(c) for c in missing_patch)
            )
        if missing_base:
            parts.append(
                "底库缺少字符：" + "、".join(_label(c) for c in missing_base)
            )
        raise PatchFailure("缺字", "；".join(parts))

    target_set = set(targets)

    # 每个字符最终应有的点阵
    desired: dict[str, bytes] = {}
    for ch, pos in base.char_pos.items():
        if ch in target_set:
            desired[ch] = patch.bitmaps[patch.char_pos[ch]]
        else:
            desired[ch] = base.bitmaps[pos]

    out_bitmaps = list(base.bitmaps)
    out_chars: list[list[str]] = [[] for _ in range(GLYPH_COUNT)]
    placed: dict[str, int] = {}

    # 1) 锁定字位：点阵原样保留；期望点阵恰好等于该字位点阵的原映射字符留在原位
    for p in sorted(locked):
        out_bitmaps[p] = base.bitmaps[p]
        for ch in base.pos_chars[p]:
            if desired[ch] == base.bitmaps[p]:
                out_chars[p].append(ch)
                placed[ch] = p

    # 2) 其余字符按相同点阵分组（相同点阵共用字位）
    groups: dict[bytes, list[str]] = {}
    for ch in base.char_pos:
        if ch in placed:
            continue
        groups.setdefault(desired[ch], []).append(ch)

    available = [p for p in range(GLYPH_COUNT) if p not in locked]
    if len(groups) > len(available):
        raise PatchFailure(
            "装不下",
            f"除去 {len(locked)} 个锁定字位后只剩 {len(available)} 个字位，"
            f"但共有 {len(groups)} 组不同点阵需要安置（相同点阵已尽量共用字位）",
        )

    # 3) 分配字位：优先整组留在原位，其次占用成员原字位，最后占用最低空位
    pool = sorted(available)
    group_items = sorted(groups.items(), key=lambda kv: min(ord(c) for c in kv[1]))

    def assign(p: int, bmp: bytes, members: list[str]) -> None:
        pool.remove(p)
        out_bitmaps[p] = bmp
        out_chars[p] = sorted(members, key=ord)
        for c in members:
            placed[c] = p

    deferred: list[tuple[bytes, list[str]]] = []
    for bmp, members in group_items:
        home = None
        for p in pool:
            # 该字位现有点阵与整组一致，且原映射字符全在本组 → 整组可留在原位
            if base.bitmaps[p] == bmp and all(c in members for c in base.pos_chars[p]):
                home = p
                break
        if home is None:
            deferred.append((bmp, members))
        else:
            assign(home, bmp, members)

    for bmp, members in deferred:
        member_positions = [base.char_pos[c] for c in members]
        candidates = [p for p in pool if p in member_positions]
        if candidates:
            # 组内成员最多的原字位优先，并列时取最小编号
            home = max(candidates, key=lambda p: (member_positions.count(p), -p))
        else:
            home = pool[0]
        assign(home, bmp, members)

    # 4) 统计与回读校验
    moves = [
        Move(ch, base.char_pos[ch], placed[ch])
        for ch in base.char_pos
        if placed[ch] != base.char_pos[ch]
    ]
    moves.sort(key=lambda m: (m.new_pos, m.old_pos))
    free_positions = sum(1 for cs in out_chars if not cs)
    shared_positions = sum(1 for cs in out_chars if len(cs) > 1)

    font_bytes = Psf2Font(bitmaps=out_bitmaps, pos_chars=out_chars).build()
    problems = verify_patch(font_bytes, base, patch, target_set, locked)
    if problems:
        raise PatchFailure("内部校验失败", "；".join(problems))

    return PatchResult(
        font_bytes=font_bytes,
        replaced=len(targets),
        moved=len(moves),
        free_positions=free_positions,
        shared_positions=shared_positions,
        locked=sorted(locked),
        moves=moves,
        implementation=IMPL_LEGACY,
    )


# ================================================================== 加速实现
def patch_font_fast(
    base: Psf2Font, patch: Psf2Font, chars: list[str], locked: set[int]
) -> PatchResult:
    """与 :func:`patch_font_legacy` 同规则、同决策，只优化字位分配的常数因子。

    关键热点（cProfile 定位）：原实现在“整组留在原位”判定中对成员列表做
    ``c in members`` 线性查找；当成千上万个别名共用一个字位时，单次判定
    退化为 O(成员数)，整轮形成 O(N²)。这里改用成员集合 O(1) 判定，
    并把“成员原字位计数”预算成字典，其余扫描顺序/ tie-break 完全不变。
    """
    targets = list(dict.fromkeys(chars))  # 去重保序
    for p in locked:
        if p < 0 or p >= GLYPH_COUNT:
            raise PatchFailure("输入无效", f"锁定字位 {p} 超出 0~{GLYPH_COUNT - 1} 范围")

    missing_patch = [c for c in targets if c not in patch.char_pos]
    missing_base = [c for c in targets if c not in base.char_pos]
    if missing_patch or missing_base:
        parts = []
        if missing_patch:
            parts.append(
                "补字库缺少字符：" + "、".join(_label(c) for c in missing_patch)
            )
        if missing_base:
            parts.append(
                "底库缺少字符：" + "、".join(_label(c) for c in missing_base)
            )
        raise PatchFailure("缺字", "；".join(parts))

    target_set = set(targets)

    # 每个字符最终应有的点阵（与原实现相同的遍历顺序）
    desired: dict[str, bytes] = {}
    for ch, pos in base.char_pos.items():
        if ch in target_set:
            desired[ch] = patch.bitmaps[patch.char_pos[ch]]
        else:
            desired[ch] = base.bitmaps[pos]

    out_bitmaps = list(base.bitmaps)
    out_chars: list[list[str]] = [[] for _ in range(GLYPH_COUNT)]
    placed: dict[str, int] = {}

    # 1) 锁定字位：点阵原样保留；期望点阵恰好等于该字位点阵的原映射字符留在原位
    for p in sorted(locked):
        out_bitmaps[p] = base.bitmaps[p]
        for ch in base.pos_chars[p]:
            if desired[ch] == base.bitmaps[p]:
                out_chars[p].append(ch)
                placed[ch] = p

    # 2) 其余字符按相同点阵分组（相同点阵共用字位）
    groups: dict[bytes, list[str]] = {}
    min_ord: dict[bytes, int] = {}
    for ch in base.char_pos:
        if ch in placed:
            continue
        bmp = desired[ch]
        members = groups.get(bmp)
        if members is None:
            groups[bmp] = [ch]
            min_ord[bmp] = ord(ch)
        else:
            members.append(ch)
            o = ord(ch)
            if o < min_ord[bmp]:
                min_ord[bmp] = o

    available = [p for p in range(GLYPH_COUNT) if p not in locked]
    if len(groups) > len(available):
        raise PatchFailure(
            "装不下",
            f"除去 {len(locked)} 个锁定字位后只剩 {len(available)} 个字位，"
            f"但共有 {len(groups)} 组不同点阵需要安置（相同点阵已尽量共用字位）",
        )

    # 3) 分配字位：优先整组留在原位，其次占用成员原字位，最后占用最低空位
    #    pool 始终按编号升序保存尚未占用的字位（与原实现的 sorted(available) 一致）
    pool = sorted(available)
    group_items = sorted(groups.items(), key=lambda kv: min_ord[kv[0]])

    def assign(p: int, bmp: bytes, members: list[str]) -> None:
        pool.remove(p)  # pool 内均为唯一整数，语义与原实现相同
        out_bitmaps[p] = bmp
        out_chars[p] = sorted(members, key=ord)
        for c in members:
            placed[c] = p

    deferred: list[tuple[bytes, list[str]]] = []
    for bmp, members in group_items:
        member_set = set(members)  # O(1) 成员判定，替代原列表线性 contains
        home = None
        for p in pool:
            # 该字位现有点阵与整组一致，且原映射字符全在本组 → 整组可留在原位
            if base.bitmaps[p] == bmp and all(
                c in member_set for c in base.pos_chars[p]
            ):
                home = p
                break
        if home is None:
            deferred.append((bmp, members))
        else:
            assign(home, bmp, members)

    for bmp, members in deferred:
        # 预算每个成员原字位的计数，等价于原实现的 member_positions.count(p)
        home_counts: dict[int, int] = {}
        for c in members:
            old_p = base.char_pos[c]
            home_counts[old_p] = home_counts.get(old_p, 0) + 1
        candidates = [p for p in pool if p in home_counts]
        if candidates:
            # 组内成员最多的原字位优先，并列时取最小编号
            home = max(candidates, key=lambda p: (home_counts[p], -p))
        else:
            home = pool[0]
        assign(home, bmp, members)

    # 4) 统计与回读校验（与原实现完全相同）
    moves = [
        Move(ch, base.char_pos[ch], placed[ch])
        for ch in base.char_pos
        if placed[ch] != base.char_pos[ch]
    ]
    moves.sort(key=lambda m: (m.new_pos, m.old_pos))
    free_positions = sum(1 for cs in out_chars if not cs)
    shared_positions = sum(1 for cs in out_chars if len(cs) > 1)

    font_bytes = Psf2Font(bitmaps=out_bitmaps, pos_chars=out_chars).build()
    problems = verify_patch(font_bytes, base, patch, target_set, locked)
    if problems:
        raise PatchFailure("内部校验失败", "；".join(problems))

    return PatchResult(
        font_bytes=font_bytes,
        replaced=len(targets),
        moved=len(moves),
        free_positions=free_positions,
        shared_positions=shared_positions,
        locked=sorted(locked),
        moves=moves,
        implementation=IMPL_FAST,
    )


def verify_patch(
    font_bytes: bytes,
    base: Psf2Font,
    patch: Psf2Font,
    targets: set[str],
    locked: set[int],
) -> list[str]:
    """回读成品字库：按字位和按字符读回的点阵都必须符合本次修补。

    返回问题列表，空列表表示校验通过。
    """
    problems: list[str] = []
    try:
        out = Psf2Font.parse(font_bytes, name="成品")
    except FontFormatError as e:
        return [f"成品回读失败：{e}"]

    # 按字位：锁定字位的点阵必须原样
    for p in sorted(locked):
        if out.bitmaps[p] != base.bitmaps[p]:
            problems.append(f"锁定字位 {p} 的点阵被改动")

    # 按字符：每个字符读回的点阵必须等于本次修补的期望点阵
    for ch, old_pos in base.char_pos.items():
        want = patch.bitmaps[patch.char_pos[ch]] if ch in targets else base.bitmaps[old_pos]
        new_pos = out.char_pos.get(ch)
        if new_pos is None:
            problems.append(f"字符 {_label(ch)} 在成品中丢失")
        elif out.bitmaps[new_pos] != want:
            problems.append(f"字符 {_label(ch)} 读回的点阵与本次修补不符")

    if set(out.char_pos) != set(base.char_pos):
        problems.append("成品字符集与底库不一致")
    return problems


def _label(ch: str) -> str:
    return f"{ch}(U+{ord(ch):04X})"
