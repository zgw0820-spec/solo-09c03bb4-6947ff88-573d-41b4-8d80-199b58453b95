"""FastAPI 修字页的端到端测试。"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.patcher import verify_patch
from app.psf2 import Psf2Font

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.fixture()
def client():
    app.state.last_result = None
    with TestClient(app) as c:
        yield c


def upload(client, base="base.psf2", patch="patch.psf2", chars="", locked=""):
    files = {
        "base_file": (base, (SAMPLES / base).read_bytes(), "application/octet-stream"),
        "patch_file": (patch, (SAMPLES / patch).read_bytes(), "application/octet-stream"),
    }
    data = {"chars": chars, "locked": locked}
    return client.post("/patch", files=files, data=data)


class TestPages:
    def test_index(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "修字台" in r.text and "底库" in r.text and "补字库" in r.text

    def test_samples_served(self, client):
        r = client.get("/samples/base.psf2")
        assert r.status_code == 200
        assert r.content[:4] == b"\x72\xb5\x4a\x86"

    def test_download_before_any_result(self, client):
        r = client.get("/download")
        assert r.status_code == 404


class TestPatchFlow:
    def test_success_and_download(self, client):
        chars = "".join(chr(0x4E00 + i) for i in range(4))  # 一丁丂七
        r = upload(client, chars=chars, locked="200, 0xC7")
        assert r.status_code == 200
        assert "修补成功" in r.text
        assert "改位字符数" in r.text and "空位数" in r.text

        d = client.get("/download")
        assert d.status_code == 200
        assert d.headers["content-type"] == "application/octet-stream"
        out = Psf2Font.parse(d.content)
        base = Psf2Font.parse((SAMPLES / "base.psf2").read_bytes())
        patch = Psf2Font.parse((SAMPLES / "patch.psf2").read_bytes())
        targets = set(chars)
        # 按字位和按字符读回都须符合本次修补
        assert verify_patch(d.content, base, patch, targets, {200, 0xC7}) == []
        for c in targets:
            assert out.bitmaps[out.char_pos[c]] == patch.bitmaps[patch.char_pos[c]]
        assert out.bitmaps[200] == base.bitmaps[200]
        assert out.bitmaps[0xC7] == base.bitmaps[0xC7]

    def test_shared_sample_frees_positions(self, client):
        chars = chr(0x4E00)
        r = upload(client, base="shared.psf2", chars=chars)
        assert r.status_code == 200
        assert "修补成功" in r.text
        out = Psf2Font.parse(client.get("/download").content)
        free = sum(1 for cs in out.pos_chars if not cs)
        assert free == 4  # 10–13、20–21 共用字位后腾出 4 个空位

    def test_output_reused_as_base(self, client):
        """下载的成品可再作底库。"""
        chars1 = "".join(chr(0x4E00 + i) for i in range(4))
        r1 = upload(client, chars=chars1, locked="250")
        assert r1.status_code == 200
        first = client.get("/download").content

        chars2 = "".join(chr(0x4E04 + i) for i in range(4))
        files = {
            "base_file": ("first.psf2", first, "application/octet-stream"),
            "patch_file": ("patch.psf2", (SAMPLES / "patch.psf2").read_bytes(), "application/octet-stream"),
        }
        r2 = client.post("/patch", files=files, data={"chars": chars2, "locked": "250-251"})
        assert r2.status_code == 200
        assert "修补成功" in r2.text
        out = Psf2Font.parse(client.get("/download").content)
        base2 = Psf2Font.parse(first)
        patch = Psf2Font.parse((SAMPLES / "patch.psf2").read_bytes())
        assert verify_patch(client.get("/download").content, base2, patch, set(chars2), {250, 251}) == []
        # 第一轮的结果仍然成立
        for c in set(chars1):
            assert out.bitmaps[out.char_pos[c]] == patch.bitmaps[patch.char_pos[c]]


class TestRejections:
    def test_truncated_rejected(self, client):
        r = upload(client, base="truncated.psf2", chars=chr(0x4E00))
        assert r.status_code == 400
        assert "截断" in r.text

    def test_bad_magic_rejected(self, client):
        r = upload(client, base="badmagic.psf2", chars=chr(0x4E00))
        assert r.status_code == 400
        assert "坏魔数" in r.text

    def test_missing_char_rejected(self, client):
        r = upload(client, chars=chr(0x4E00) + "龘")  # 补字库和底库都没有“龘”
        assert r.status_code == 400
        assert "缺字" in r.text and "龘" in r.text

    def test_does_not_fit_rejected(self, client):
        # 锁定 ch(9) 所在的 9 号字位并换它 → 新点阵无处安置
        r = upload(client, chars=chr(0x4E09), locked="9")
        assert r.status_code == 400
        assert "装不下" in r.text

    def test_invalid_locked_input(self, client):
        r = upload(client, chars=chr(0x4E00), locked="三百")
        assert r.status_code == 400
        assert "输入无效" in r.text

    def test_previous_result_survives_failure(self, client):
        """上一份成品在修补失败后仍可下载。"""
        chars = chr(0x4E00)
        ok = upload(client, chars=chars)
        assert ok.status_code == 200
        good = client.get("/download").content

        bad = upload(client, base="truncated.psf2", chars=chars)
        assert bad.status_code == 400
        assert "上一份成品仍可下载" in bad.text

        again = client.get("/download")
        assert again.status_code == 200
        assert again.content == good  # 仍是上一份成品
