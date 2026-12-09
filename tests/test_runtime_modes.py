"""运行时开关与作业队列的语义测试（FastAPI TestClient + 真实工作线程）。

覆盖：
- /api/mode 与网页表单 /mode 切换即时生效、非法值拒收；
- /patch 结果页标注实际交付实现，切换后新请求使用新实现；
- 队列“派发瞬间绑定实现”：在途作业不受切换影响；排队中、尚未派发的
  作业在回退后按新开关（原实现）交付；
- 作业 API、作业页、作业下载；失败后 /download 仍为最近成功成品。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.runtime as runtime
from app.main import app, job_manager, mode_store
from app.patcher import patch_font_fast as real_patch_font_fast

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.fixture()
def client():
    app.state.last_result = None
    mode_store.set_mode("fast", reason="测试初始化")
    with TestClient(app) as c:
        yield c
    mode_store.set_mode("fast", reason="测试收尾")


def files_for(name: str):
    return (name, (SAMPLES / name).read_bytes(), "application/octet-stream")


def post_patch(client, chars="一", locked="", base="base.psf2", patch="patch.psf2"):
    return client.post(
        "/patch",
        files={"base_file": files_for(base), "patch_file": files_for(patch)},
        data={"chars": chars, "locked": locked},
    )


def submit_job(client, chars="一", locked="", base="base.psf2", patch="patch.psf2"):
    r = client.post(
        "/api/jobs",
        files={"base_file": files_for(base), "patch_file": files_for(patch)},
        data={"chars": chars, "locked": locked},
    )
    assert r.status_code == 202, r.text
    return r.json()["id"]


def wait_job(client, jid: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/jobs/{jid}")
        assert r.status_code == 200
        job = r.json()
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {jid} did not finish")


class TestModeSwitch:
    def test_api_get_default_and_toggle(self, client):
        r = client.get("/api/mode")
        assert r.status_code == 200
        assert r.json()["mode"] == "fast"
        assert "加速字位分配" in r.json()["label"]

        r = client.post("/api/mode", json={"mode": "legacy"})
        assert r.status_code == 200 and r.json()["mode"] == "legacy"
        assert client.get("/api/mode").json()["mode"] == "legacy"

        r = client.post("/api/mode", json={"mode": "turbo"})
        assert r.status_code == 400

    def test_form_post_redirects_and_home_shows_panel(self, client):
        r = client.post("/mode", data={"mode": "legacy"}, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/?mode_saved=1"
        home = client.get("/").text
        assert "字位分配实现" in home
        assert "原始字位分配（legacy）" in home
        assert 'name="mode" value="legacy" checked' in home
        assert 'name="mode" value="fast"' in home  # 另一个单选项仍在
        # 样库目录与首页都含大量别名样例
        assert "/samples/aliases.psf2" in home
        assert client.get("/samples/aliases.psf2").status_code == 200

    def test_patch_page_labels_actual_implementation(self, client):
        mode_store.set_mode("legacy")
        r = post_patch(client, chars="".join(chr(0x4E00 + i) for i in range(4)))
        assert r.status_code == 200
        assert "修补成功" in r.text
        assert "原始字位分配（legacy）" in r.text

        mode_store.set_mode("fast")
        r = post_patch(client, chars="".join(chr(0x4E00 + i) for i in range(4)))
        assert r.status_code == 200
        assert "加速字位分配（fast）" in r.text


class TestJobQueueBinding:
    def test_queued_job_uses_mode_at_dispatch_after_rollback(self, client, monkeypatch):
        """J1 在 fast 下派发并被阻塞在“加速函数”里；J2 排队；回退 legacy 后
        放行 J1；J2 派发时读到 legacy，必须按原实现交付。"""
        mode_store.set_mode("fast")

        entered = threading.Event()
        release = threading.Event()

        def slow_fast(base, patch, chars, locked):
            entered.set()
            assert release.wait(15), "slow_fast 未被放行"
            return real_patch_font_fast(base, patch, chars, locked)

        monkeypatch.setattr(runtime, "patch_font_fast", slow_fast)

        j1 = submit_job(client, chars="一")
        assert entered.wait(5), "J1 的加速实现未开始"
        j1_summary = client.get(f"/api/jobs/{j1}").json()
        assert j1_summary["status"] == "running"
        assert j1_summary["implementation"] == "fast"  # 派发瞬间绑定

        j2 = submit_job(client, chars="一")  # 与 J1 同参数，排队
        # 确认 J2 确实在队列中
        deadline = time.time() + 5
        while time.time() < deadline:
            j2_summary = client.get(f"/api/jobs/{j2}").json()
            if j2_summary["status"] == "queued":
                break
            time.sleep(0.01)
        else:
            raise AssertionError("J2 没有进入排队状态")
        assert j2_summary["mode_at_submit"] == "fast"

        # 回退：切换必须立即返回，不等 J1
        t0 = time.perf_counter()
        r = client.post("/api/mode", json={"mode": "legacy"})
        toggle_ms = (time.perf_counter() - t0) * 1000
        assert r.status_code == 200
        assert toggle_ms < 2000

        release.set()
        j1_final = wait_job(client, j1)
        j2_final = wait_job(client, j2)

        assert j1_final["status"] == "succeeded"
        assert j1_final["implementation"] == "fast"  # 在途作业保持绑定
        assert j2_final["status"] == "succeeded"
        assert j2_final["implementation"] == "legacy"  # 排队作业派发时已回退

        # 结果页标注实际实现
        assert "加速字位分配（fast）" in client.get(f"/jobs/{j1}").text
        assert "原始字位分配（legacy）" in client.get(f"/jobs/{j2}").text

        # 同参数两路成品逐字节相同（fast 包装器最终调用真实 fast）
        b1 = client.get(f"/jobs/{j1}/download").content
        b2 = client.get(f"/jobs/{j2}/download").content
        assert b1 == b2
        assert b1[:4] == b"\x72\xb5\x4a\x86"

    def test_jobs_api_list_detail_and_failure_keeps_download(self, client):
        jid = submit_job(client, chars="一")
        job = wait_job(client, jid)
        assert job["status"] == "succeeded" and job["implementation"] in ("fast", "legacy")

        listing = client.get("/api/jobs").json()["jobs"]
        assert any(j["id"] == jid for j in listing)

        page = client.get(f"/jobs/{jid}")
        assert page.status_code == 200
        assert "修补成功" in page.text and "实际交付实现" in page.text

        good = client.get("/download").content
        assert good[:4] == b"\x72\xb5\x4a\x86"

        # 失败作业（截断库）
        bad = submit_job(client, chars="一", base="truncated.psf2")
        bad_job = wait_job(client, bad)
        assert bad_job["status"] == "failed"
        assert bad_job["category"] == "截断"
        bad_page = client.get(f"/jobs/{bad}")
        assert bad_page.status_code == 200 and "修补失败：截断" in bad_page.text

        # 最近成功成品仍可下载且未被失败覆盖
        again = client.get("/download")
        assert again.status_code == 200
        assert again.content == good

    def test_unknown_job_404(self, client):
        assert client.get("/api/jobs/nope").status_code == 404
        assert client.get("/jobs/nope").status_code == 404
        assert client.get("/jobs/nope/download").status_code == 404
