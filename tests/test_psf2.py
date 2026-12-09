"""PSF2 解析与生成的单元测试。"""
import struct

import pytest

from app.psf2 import (
    GLYPH_BYTES,
    GLYPH_COUNT,
    HEADER_SIZE,
    PSF2_MAGIC,
    FontFormatError,
    Psf2Font,
)


def make_font() -> Psf2Font:
    """合法字库：含共用字位（两个字符合用一个字位）与空位。"""
    bitmaps = [bytes([i]) * GLYPH_BYTES for i in range(GLYPH_COUNT)]
    pos_chars: list[list[str]] = [[] for _ in range(GLYPH_COUNT)]
    pos_chars[0] = ["乙", "甲"]           # 共用字位（按码位排序）
    pos_chars[5] = ["丙"]
    pos_chars[255] = ["丁"]
    return Psf2Font(bitmaps=bitmaps, pos_chars=pos_chars)


def build_raw(table: bytes) -> bytes:
    """直接拼头部 + 点阵 + 自定义映射表，用于构造畸形字库。"""
    header = PSF2_MAGIC + struct.pack("<7I", 0, HEADER_SIZE, 1, GLYPH_COUNT, GLYPH_BYTES, 16, 16)
    glyphs = b"".join(bytes([i]) * GLYPH_BYTES for i in range(GLYPH_COUNT))
    return header + glyphs + table


def expect(category: str, data: bytes):
    with pytest.raises(FontFormatError) as excinfo:
        Psf2Font.parse(data)
    assert excinfo.value.category == category
    return excinfo.value


class TestRoundTrip:
    def test_build_then_parse(self):
        font = make_font()
        again = Psf2Font.parse(font.build())
        assert again.bitmaps == font.bitmaps
        assert again.pos_chars == font.pos_chars
        assert again.char_pos == font.char_pos

    def test_header_layout(self):
        data = make_font().build()
        assert data[:4] == PSF2_MAGIC
        magic, version, headersize, flags, length, charsize, height, width = struct.unpack_from(
            "<8I", data, 0
        )
        assert (version, headersize, length, charsize, height, width) == (0, 32, 256, 32, 16, 16)
        assert flags & 1  # 带 Unicode 映射表

    def test_char_pos_lookup(self):
        font = make_font()
        assert font.char_pos == {"甲": 0, "乙": 0, "丙": 5, "丁": 255}


class TestRejections:
    def test_bad_magic(self):
        data = b"DEAD" + make_font().build()[4:]
        err = expect("坏魔数", data)
        assert "魔数" in err.detail

    def test_truncated_header(self):
        expect("截断", make_font().build()[:20])

    def test_truncated_glyphs(self):
        data = make_font().build()[: HEADER_SIZE + 100 * GLYPH_BYTES + 7]
        expect("截断", data)

    def test_truncated_table(self):
        # 映射表只有 255 个结束符，第 255 字位缺少 0xFF
        expect("截断", build_raw(b"\xff" * 255))

    def test_truncated_table_midway(self):
        data = make_font().build()
        expect("截断", data[:-1])  # 砍掉最后一个结束符

    def test_empty_file(self):
        expect("截断", b"")

    def test_no_unicode_table(self):
        data = bytearray(make_font().build())
        struct.pack_into("<I", data, 12, 0)  # flags = 0
        expect("无效映射", bytes(data))

    def test_multi_char_sequence(self):
        # 第 0 字位映射到两个字符组成的序列 "ab"（非单字符映射）
        err = expect("无效映射", build_raw("ab".encode() + b"\xff" + b"\xff" * 255))
        assert "多字符" in err.detail

    def test_duplicate_char(self):
        # “丙”同时映射到第 0、1 字位
        table = "丙".encode() + b"\xff" + "丙".encode() + b"\xff" + b"\xff" * 254
        err = expect("无效映射", build_raw(table))
        assert "丙" in err.detail

    def test_empty_entry(self):
        # 第 0 字位以 0xFE 开头（空项）
        expect("无效映射", build_raw(b"\xfe" + b"\xff" * 256))

    def test_invalid_utf8(self):
        expect("无效映射", build_raw(b"\xc3\x28\xff" + b"\xff" * 255))

    def test_wrong_glyph_count(self):
        data = bytearray(make_font().build())
        struct.pack_into("<I", data, 16, 255)  # length = 255
        expect("规格不符", bytes(data))

    def test_wrong_size(self):
        data = bytearray(make_font().build())
        struct.pack_into("<I", data, 24, 8)  # height = 8
        expect("规格不符", bytes(data))

    def test_wrong_charsize(self):
        data = bytearray(make_font().build())
        struct.pack_into("<I", data, 20, 16)  # charsize = 16
        expect("规格不符", bytes(data))

    def test_wrong_version(self):
        data = bytearray(make_font().build())
        struct.pack_into("<I", data, 4, 1)  # version = 1
        expect("规格不符", bytes(data))


class TestModelValidation:
    def test_bitmap_count(self):
        with pytest.raises(ValueError):
            Psf2Font(bitmaps=[b"\x00" * 32] * 255, pos_chars=[[] for _ in range(GLYPH_COUNT)])

    def test_bitmap_size(self):
        with pytest.raises(ValueError):
            Psf2Font(
                bitmaps=[b"\x00" * 31] + [b"\x00" * 32] * 255,
                pos_chars=[[] for _ in range(GLYPH_COUNT)],
            )

    def test_duplicate_char_in_model(self):
        pos_chars = [[] for _ in range(GLYPH_COUNT)]
        pos_chars[3] = ["甲"]
        pos_chars[7] = ["甲"]
        with pytest.raises(ValueError):
            Psf2Font(bitmaps=[b"\x00" * 32] * 256, pos_chars=pos_chars)
