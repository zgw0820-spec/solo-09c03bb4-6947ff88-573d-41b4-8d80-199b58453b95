#!/usr/bin/env python3
"""实测脚本：换字 → 下载 → 回读校验 → 成品再作底库 → 再回读 → 拒收检查。"""
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.patcher import verify_patch  # noqa: E402
from app.psf2 import Psf2Font  # noqa: E402

BASE = "http://127.0.0.1:8000"
SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def post_patch(base_bytes, patch_bytes, chars, locked):
    boundary = "X" * 24
    parts = []

    def field(name, value):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())

    def filefield(name, filename, data):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n"
        )

    filefield("base_file", "base.psf2", base_bytes)
    filefield("patch_file", "patch.psf2", patch_bytes)
    field("chars", chars)
    field("locked", locked)
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(BASE + "/patch", data=b"".join(parts), method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def download():
    with urllib.request.urlopen(BASE + "/download") as resp:
        return resp.status, resp.read()


def main():
    base_b = (SAMPLES / "base.psf2").read_bytes()
    patch_b = (SAMPLES / "patch.psf2").read_bytes()
    base = Psf2Font.parse(base_b)
    patch = Psf2Font.parse(patch_b)

    # 1) 换字：U+4E00..U+4E03，锁定 200 与 0xC7
    targets1 = {chr(0x4E00 + i) for i in range(4)}
    status, html = post_patch(base_b, patch_b, "".join(targets1), "200, 0xC7")
    assert status == 200 and "修补成功" in html, f"第一次修补失败: {status}"
    status, product1 = download()
    assert status == 200
    problems = verify_patch(product1, base, patch, targets1, {200, 0xC7})
    assert problems == [], problems
    out1 = Psf2Font.parse(product1)
    for c in targets1:  # 按字符读回 = 补字库点阵
        assert out1.bitmaps[out1.char_pos[c]] == patch.bitmaps[patch.char_pos[c]]
    for p in (200, 0xC7):  # 按字位读回：锁定字位原样
        assert out1.bitmaps[p] == base.bitmaps[p]
    print("1) 换字+回读：OK（4 字换阵，锁定 199/200 原样）")

    # 2) 成品再作底库：换 U+4E04..U+4E07，锁定 250-251
    targets2 = {chr(0x4E04 + i) for i in range(4)}
    status, html = post_patch(product1, patch_b, "".join(targets2), "250-251")
    assert status == 200 and "修补成功" in html, f"第二次修补失败: {status}"
    status, product2 = download()
    base2 = Psf2Font.parse(product1)
    problems = verify_patch(product2, base2, patch, targets2, {250, 251})
    assert problems == [], problems
    out2 = Psf2Font.parse(product2)
    for c in targets1:  # 第一轮的结果仍然成立
        assert out2.bitmaps[out2.char_pos[c]] == patch.bitmaps[patch.char_pos[c]]
    print("2) 成品再作底库+回读：OK（两轮换字结果都符合）")

    # 3) 共享字位样库：腾出 4 个空位
    shared_b = (SAMPLES / "shared.psf2").read_bytes()
    status, html = post_patch(shared_b, patch_b, "一", "")
    assert status == 200 and "空位数" in html
    _, product3 = download()
    out3 = Psf2Font.parse(product3)
    free = sum(1 for cs in out3.pos_chars if not cs)
    assert free == 4, free
    print("3) 共享字位：OK（相同点阵共用字位，腾出 4 个空位）")

    # 4) 拒收检查
    cases = [
        ("truncated.psf2", "截断"),
        ("badmagic.psf2", "坏魔数"),
    ]
    for fname, keyword in cases:
        status, html = post_patch((SAMPLES / fname).read_bytes(), patch_b, "一", "")
        assert status == 400 and keyword in html, (fname, status)
        print(f"4) 拒收 {fname}：OK（{keyword}）")

    # 缺字
    status, html = post_patch(base_b, patch_b, "一龘", "")
    assert status == 400 and "缺字" in html and "龘" in html
    print("4) 拒收 缺字：OK")

    # 装不下：锁定“丁”(U+4E01) 所在的 1 号字位并换它
    status, html = post_patch(base_b, patch_b, "丁", "1")
    assert status == 400 and "装不下" in html
    print("4) 拒收 装不下：OK")

    # 5) 上一份成品仍可下载（最后一次失败后，成品仍是第 3 步的产物）
    status, again = download()
    assert status == 200 and again == product3
    print("5) 失败后上一份成品仍可下载：OK")

    print("全部实测通过")


if __name__ == "__main__":
    main()
