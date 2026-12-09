#!/usr/bin/env python3
"""端到端演示：实现开关切换、回退语义与在途作业完成时间（对运行中的修字台）。

用法：

    # 先启动服务（本机或容器）：
    .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
    # 或 docker compose up --build
    # 然后：
    .venv/bin/python scripts/demo_rollback.py [BASE_URL]

脚本用标准库实现 multipart 上传与 JSON API 轮询，不依赖 httpx；
在容器内可直接 `docker compose exec fontpatch python scripts/demo_rollback.py`。

演示时间线（单工作线程 FIFO 队列 + 派发瞬间绑定实现）：

1. 开关置 legacy，提交重型别名作业 L0（原实现约数秒）→ 它成为“在途”作业；
2. L0 运行期间把开关切到 fast（启用加速），记录切换接口往返耗时（立即返回）；
3. 趁 L0 在跑，提交 Fq —— 它进入队列，提交时开关为 fast（“尚未发布”的加速修补）；
4. 立即把开关回退到 legacy，同样记录往返耗时（不等 L0 结束）；
5. L0 完成：实际实现 legacy，打印开始/完成时刻与处理耗时（在途何时完成）；
6. 队列中的 Fq 被派发时读到 legacy → 虽以 fast 状态提交，仍按原实现交付；
7. 回退后再提交小型新请求 N1 → 派发实现 legacy（新请求按原实现处理）；
8. 切到 fast 提交 F1（同一别名参数）→ fast 交付，且三份同参数成品 SHA-256 相同；
9. 提交截断库作业触发拒收 → 失败分类一致，/download 仍是最近成功成品（F1）；
10. 最后走一次传统表单 POST /patch（fast），结果页 HTML 标注“加速字位分配”。
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
BOUNDARY = "DemoBoundary" + "0" * 16


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def http_request(method: str, url: str, *, data: bytes | None = None,
                 headers: dict[str, str] | None = None, timeout: float = 60.0):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def api_get(path: str):
    status, body, _ = http_request("GET", BASE + path)
    return status, json.loads(body.decode("utf-8"))


def api_set_mode(mode: str) -> float:
    payload = json.dumps({"mode": mode}).encode("utf-8")
    t0 = time.perf_counter()
    status, body, _ = http_request(
        "POST", BASE + "/api/mode", data=payload,
        headers={"Content-Type": "application/json"},
    )
    dt = (time.perf_counter() - t0) * 1000
    assert status == 200, f"切换模式失败 {status}: {body[:200]!r}"
    info = json.loads(body.decode())
    assert info["mode"] == mode, info
    return dt


def multipart(fields: dict[str, str], files: list[tuple[str, str, bytes]]) -> bytes:
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
            f"{value}\r\n".encode("utf-8")
        )
    for name, filename, data in files:
        chunks.append(
            f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"{name}\"; "
            f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
            + data + b"\r\n"
        )
    chunks.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(chunks)


def post_job(chars: str, locked: str, base_name: str, base_bytes: bytes,
             patch_name: str = "patch.psf2", patch_bytes: bytes | None = None):
    patch_bytes = patch_bytes if patch_bytes is not None else PATCH_B
    body = multipart(
        {"chars": chars, "locked": locked},
        [("base_file", base_name, base_bytes), ("patch_file", patch_name, patch_bytes)],
    )
    status, resp, _ = http_request(
        "POST", BASE + "/api/jobs", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
    )
    assert status == 202, f"提交作业失败 {status}: {resp[:300]!r}"
    return json.loads(resp.decode("utf-8"))


def post_patch_form(chars: str, locked: str, base_name: str, base_bytes: bytes,
                     patch_name: str = "patch.psf2", patch_bytes: bytes | None = None):
    patch_bytes = patch_bytes if patch_bytes is not None else PATCH_B
    body = multipart(
        {"chars": chars, "locked": locked},
        [("base_file", base_name, base_bytes), ("patch_file", patch_name, patch_bytes)],
    )
    status, resp, _ = http_request(
        "POST", BASE + "/patch", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
        timeout=300,
    )
    return status, resp.decode("utf-8", errors="replace")


def wait_job(jid: str, timeout: float = 180.0) -> dict:
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        status, job = api_get(f"/api/jobs/{jid}")
        assert status == 200, f"轮询作业失败 {jid}: {status}"
        if job["status"] != last:
            log(f"  作业 {jid[:8]} 状态 {job['status']}（派发实现={job.get('implementation')}，"
                f"提交时开关={job.get('mode_at_submit')}）")
            last = job["status"]
        if job["status"] in ("succeeded", "failed"):
            if job.get("duration_ms") is None and job["status"] == "succeeded":
                time.sleep(0.05)
                _, job = api_get(f"/api/jobs/{jid}")
            return job
        time.sleep(0.05)
    raise TimeoutError(f"作业 {jid} 超时未完成")


def job_download(jid: str) -> bytes:
    status, body, _ = http_request("GET", f"{BASE}/jobs/{jid}/download", timeout=120)
    assert status == 200, f"下载作业成品失败 {jid}: {status}"
    assert body[:4] == b"\x72\xb5\x4a\x86", "下载内容不是 PSF2"
    return body


def get_download() -> tuple[int, bytes]:
    status, body, _ = http_request("GET", BASE + "/download", timeout=60)
    return status, body


def job_page_has_impl(jid: str, label_fragment: str) -> bool:
    status, body, _ = http_request("GET", f"{BASE}/jobs/{jid}")
    return status == 200 and label_fragment in body.decode("utf-8", errors="replace")


def wait_server() -> None:
    for _ in range(120):
        try:
            status, _ = api_get("/api/mode")
            if status == 200:
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"服务 {BASE} 不可达")


ALIAS_B = (SAMPLES / "aliases.psf2").read_bytes()
BASE_B = (SAMPLES / "base.psf2").read_bytes()
TRUNC_B = (SAMPLES / "truncated.psf2").read_bytes()
PATCH_B = (SAMPLES / "patch.psf2").read_bytes()
ALIAS_PARAMS = ("一", "")  # aliases.psf2 + patch.psf2，换 U+4E00（别名库 1 号字位）

failures: list[str] = []


def check(cond: bool, ok_msg: str, bad_msg: str) -> None:
    log(("  ✅ " if cond else "  ❌ ") + (ok_msg if cond else bad_msg))
    if not cond:
        failures.append(bad_msg)


def main() -> int:
    wait_server()
    _, mode_info = api_get("/api/mode")
    log(f"服务就绪：{BASE}，当前开关={mode_info['mode']}（{mode_info['label']}）")

    # 1) 先置于 legacy，提交重型在途作业 L0
    dt = api_set_mode("legacy")
    log(f"1) 切换到 legacy：API 往返 {dt:.1f} ms")
    l0 = post_job(*ALIAS_PARAMS, base_name="aliases.psf2", base_bytes=ALIAS_B)
    log(f"2) 提交重型别名作业 L0={l0['id']}（legacy 下约数秒）")

    # 等到 L0 真正进入 running（派发瞬间已绑定 legacy）
    l0_running = None
    for _ in range(200):
        _, j = api_get(f"/api/jobs/{l0['id']}")
        if j["status"] == "running":
            l0_running = j
            break
        if j["status"] in ("succeeded", "failed"):
            break
        time.sleep(0.02)
    check(l0_running is not None, "L0 已进入修补中（在途）", "未能观察到 L0 running 状态")

    # 2/3) 在 L0 在途期间启用加速，再提交排队作业 Fq
    dt_fast = api_set_mode("fast")
    _, mode_now = api_get("/api/mode")
    _, l0_now = api_get(f"/api/jobs/{l0['id']}")
    log(f"3) L0 在途时启用 fast：切换往返 {dt_fast:.1f} ms；"
        f"此时 L0 状态={l0_now['status']}（切换没有等待在途作业）")
    check(l0_now["status"] == "running", "切换接口立即返回，L0 仍在途（无需等待）",
          f"切换后 L0 状态异常：{l0_now['status']}")

    fq = post_job(*ALIAS_PARAMS, base_name="aliases.psf2", base_bytes=ALIAS_B)
    log(f"4) 提交 Fq={fq['id']}：提交时开关=fq={fq['mode_at_submit']}，应在 L0 后排队")
    check(fq["mode_at_submit"] == "fast", "Fq 以 fast 开关提交（排队中、尚未派发）",
          f"Fq 提交时开关应为 fast，实际 {fq['mode_at_submit']}")

    # 4) 立即回退到 legacy —— 不等 L0/Fq
    dt_rollback = api_set_mode("legacy")
    _, l0_now2 = api_get(f"/api/jobs/{l0['id']}")
    log(f"5) 回退 legacy：切换往返 {dt_rollback:.1f} ms；L0 状态={l0_now2['status']}，Fq 状态=queued")
    check(dt_rollback < 1000, f"回退切换即时生效（{dt_rollback:.0f} ms < 1s）",
          f"回退切换耗时过长：{dt_rollback:.0f} ms")

    # 5) 等 L0 完成：在途作业按绑定时的 legacy 交付
    l0_final = wait_job(l0["id"])
    log(f"6) L0 完成：status={l0_final['status']}，实际实现={l0_final['implementation']}，"
        f"处理耗时={l0_final['duration_ms']:.0f} ms，"
        f"开始={time.strftime('%H:%M:%S', time.localtime(l0_final['started_at']))} "
        f"完成={time.strftime('%H:%M:%S', time.localtime(l0_final['finished_at']))}")
    check(l0_final["status"] == "succeeded" and l0_final["implementation"] == "legacy",
          "在途 L0 未受切换影响，按原实现交付", "L0 实现/状态不符合预期")
    check(job_page_has_impl(l0["id"], "原始字位分配"), "L0 结果页标注“原始字位分配（legacy）”",
          "L0 结果页缺少 legacy 实现标注")
    l0_bytes = job_download(l0["id"])
    l0_sha = hashlib.sha256(l0_bytes).hexdigest()

    # 6) Fq 派发时开关已是 legacy → 按原实现交付（尽管它在 fast 状态下提交）
    fq_final = wait_job(fq["id"])
    log(f"7) 排队作业 Fq 完成：实际实现={fq_final['implementation']}，"
        f"处理耗时={fq_final['duration_ms']:.0f} ms（与 legacy 同量级说明确实走了原实现）")
    check(fq_final["status"] == "succeeded" and fq_final["implementation"] == "legacy",
          "回退后才派发的“加速提交”作业 Fq 按原实现交付", "Fq 未按回退后的 legacy 交付")
    check(fq_final["duration_ms"] is not None and fq_final["duration_ms"] > 500,
          f"Fq 耗时 {fq_final['duration_ms']:.0f} ms 符合 legacy O(N²) 量级",
          f"Fq 耗时异常（疑似走了加速）：{fq_final['duration_ms']}")
    fq_bytes = job_download(fq["id"])
    fq_sha = hashlib.sha256(fq_bytes).hexdigest()
    check(l0_sha == fq_sha, f"L0/Fq 同参数成品逐字节相同（{l0_sha[:16]}…）",
          f"L0/Fq 成品不一致：{l0_sha} vs {fq_sha}")

    # 7) 回退后的新请求 N1（小库，快速）→ legacy；参数与 README 试用一致
    n1 = post_job("一丁丂七", "200, 0xC7", base_name="base.psf2", base_bytes=BASE_B)
    n1_final = wait_job(n1["id"])
    check(n1_final["status"] == "succeeded" and n1_final["implementation"] == "legacy",
          "回退后新请求 N1 按原实现处理",
          f"N1 实现/状态不符：{n1_final.get('status')} {n1_final.get('implementation')} "
          f"{n1_final.get('category') or ''} {n1_final.get('detail') or ''}")
    log(f"8) 回退后新请求 N1={n1['id']}：实现={n1_final['implementation']}，"
        f"耗时={n1_final['duration_ms']:.0f} ms")

    # 8) 切 fast 跑同一别名参数 F1 → fast，且三份字节一致
    api_set_mode("fast")
    f1 = post_job(*ALIAS_PARAMS, base_name="aliases.psf2", base_bytes=ALIAS_B)
    f1_final = wait_job(f1["id"])
    log(f"9) 加速作业 F1 完成：实际实现={f1_final['implementation']}，"
        f"处理耗时={f1_final['duration_ms']:.0f} ms")
    check(f1_final["status"] == "succeeded" and f1_final["implementation"] == "fast",
          "启用加速后 F1 按 fast 交付", f"F1 实现不符：{f1_final.get('implementation')}")
    check(f1_final["duration_ms"] is not None and f1_final["duration_ms"] < 500,
          f"F1 耗时 {f1_final['duration_ms']:.0f} ms 符合加速量级",
          f"F1 耗时异常：{f1_final['duration_ms']}")
    check(job_page_has_impl(f1["id"], "加速字位分配"), "F1 结果页标注“加速字位分配（fast）”",
          "F1 结果页缺少 fast 实现标注")
    f1_bytes = job_download(f1["id"])
    f1_sha = hashlib.sha256(f1_bytes).hexdigest()
    check(f1_sha == l0_sha == fq_sha,
          f"同参数三路（legacy 在途 / legacy 排队补发 / fast）成品逐字节相同：{f1_sha[:16]}…",
          f"成品哈希不一致：L0={l0_sha[:16]} Fq={fq_sha[:16]} F1={f1_sha[:16]}")

    # 9) 失败作业：截断库 → 拒收；/download 仍为最近成功成品 F1
    bad = post_job("一", "", base_name="truncated.psf2", base_bytes=TRUNC_B)
    bad_final = wait_job(bad["id"])
    check(bad_final["status"] == "failed" and bad_final["category"] == "截断",
          f"截断样例被拒收：{bad_final['category']}（{bad_final['detail'][:40]}…）",
          f"截断作业结果不符：{bad_final['status']} {bad_final.get('category')}")
    dl_status, dl_bytes = get_download()
    check(dl_status == 200 and hashlib.sha256(dl_bytes).hexdigest() == f1_sha,
          "修补失败后 /download 仍是最近成功成品（F1，字节一致）",
          f"/download 状态={dl_status} 或内容已被失败覆盖")

    # 10) 传统表单 POST /patch（fast）：同步结果页必须带实现标注与成功信息
    status, html = post_patch_form(*ALIAS_PARAMS, base_name="aliases.psf2", base_bytes=ALIAS_B)
    check(status == 200 and "修补成功" in html and "加速字位分配" in html,
          "表单 /patch 成功页标注实际实现（加速）", f"表单流程异常 status={status}")
    dl2_status, dl2_bytes = get_download()
    check(dl2_status == 200 and hashlib.sha256(dl2_bytes).hexdigest() == f1_sha,
          "表单修补后 /download 成品仍与基准字节一致", "表单成品与基准不一致")

    # 恢复默认开关
    api_set_mode("fast")
    log("\n================ 演示结论 ================")
    log(f"legacy 别名作业耗时：L0={l0_final['duration_ms']:.0f} ms，Fq={fq_final['duration_ms']:.0f} ms")
    log(f"fast   别名作业耗时：F1={f1_final['duration_ms']:.0f} ms（同机同参数）")
    log(f"成品 SHA-256：{f1_sha}")
    if failures:
        log(f"演示发现 {len(failures)} 项不符：")
        for f in failures:
            log("  - " + f)
        return 1
    log("全部语义演示通过：切换即时、在途按绑定实现完成并标注、排队作业回退后按原实现交付、"
        "新请求按当前开关、三路成品逐字节相同、失败保留最近成品。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
