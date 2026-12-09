"""救援终端字库修字台：FastAPI 修字页。

旧工具按字位画图标，新菜单按 Unicode 取字。本页上传底库与补字库
（只收 16×16 点阵、256 字位、单字符映射的 PSF2），把选中字符的点阵
换成补字库里的点阵，锁定字位原样保留，相同点阵共用字位。

运行时提供两套字位分配实现：``fast``（加速）与 ``legacy``（原实现），
网页 / API 可随时切换、无需重启；修补作业经 FIFO 队列在工作线程中
派发，派发瞬间绑定当前实现，结果页如实标注实际交付所用的实现。
"""
from __future__ import annotations

import html
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from pydantic import BaseModel

from .patcher import (
    IMPLEMENTATION_LABELS,
    IMPL_FAST,
    IMPL_LEGACY,
    PatchFailure,
    PatchResult,
)
from .runtime import JobManager, PatchJob, ModeStore

MAX_UPLOAD = 1 << 20  # 单个上传文件上限 1 MiB（正常 PSF2 约 8.7 KiB，别名样库约 107 KiB）
SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"
SAMPLE_FILES = {
    "base.psf2": "底库样例（U+4E00–U+4EFF，256 字位，点阵两两不同）",
    "patch.psf2": "补字库样例（前 32 字位为 U+4E00–U+4E1F 的新点阵）",
    "shared.psf2": "共享字位样例（10–13、20–21 号字位点阵重复，修补后腾出 4 个空位）",
    "aliases.psf2": "大量别名样例（20000 个 CJK 扩展 B 区字符共用 0 号字位点阵，复现多别名共用字位的分配耗时）",
    "truncated.psf2": "截断样例（点阵数据中途被截断，用于验证拒收）",
    "badmagic.psf2": "坏魔数样例（用于验证拒收）",
}

app = FastAPI(title="救援终端字库修字台")
app.state.last_result = None  # 上一份成品：{"bytes", "filename", "time", "stats", "implementation"}

# 实现开关默认启用加速；网页可随时退回原实现，无需重启进程。
mode_store = ModeStore(initial=IMPL_FAST)
job_manager = JobManager(mode_store)


def publish_job(job: PatchJob) -> None:
    """作业成功后发布“最近成功成品”，供 /download 下载。

    由 JobManager 在作业成功收尾时调用（此刻终态字段可能尚未全部写回，
    因此以 ``job.result`` 为准，不检查 ``job.status``）。
    """
    if job.result is None:
        return
    now = datetime.now()
    filename = f"patched_{now:%Y%m%d_%H%M%S}_{job.id[:6]}.psf2"
    job.filename = filename
    job.published_at = now.strftime("%Y-%m-%d %H:%M:%S")
    app.state.last_result = {
        "bytes": job.result.font_bytes,
        "filename": filename,
        "time": job.published_at,
        "stats": job.result,
        "implementation": job.implementation or job.result.implementation,
        "job_id": job.id,
    }


job_manager.on_success = publish_job


# ------------------------------------------------------------------ 输入解析
def parse_chars(text: str) -> list[str]:
    """要换的字符：空白、半角/全角逗号只作分隔，其余每个字符都是一个目标。"""
    seen: dict[str, None] = {}
    for ch in text:
        if ch.isspace() or ch in ",，":
            continue
        seen.setdefault(ch)
    return list(seen)


def parse_locked(text: str) -> set[int]:
    """锁定字位：十进制、0x 十六进制、a-b 区间，逗号/空白分隔，范围 0~255。"""
    positions: set[int] = set()
    tokens = [t for t in re.split(r"[\s,，]+", text.strip()) if t]
    bad: list[str] = []
    for tok in tokens:
        m = re.fullmatch(r"(0[xX][0-9a-fA-F]+|\d+)(?:-(0[xX][0-9a-fA-F]+|\d+))?", tok)
        if not m:
            bad.append(tok)
            continue
        a = _to_int(m.group(1))
        b = _to_int(m.group(2)) if m.group(2) else a
        if a > b:
            a, b = b, a
        if b > 255:
            bad.append(tok)
            continue
        positions.update(range(a, b + 1))
    if bad:
        raise PatchFailure(
            "输入无效",
            "无法识别的锁定字位：" + "、".join(bad) + "（支持十进制、0x 十六进制和 a-b 区间，范围 0~255）",
        )
    return positions


def _to_int(token: str) -> int:
    return int(token, 16) if token.lower().startswith("0x") else int(token, 10)


async def read_upload(upload: UploadFile, label: str) -> bytes:
    data = await upload.read()
    if not data:
        raise PatchFailure("输入无效", f"{label}没有收到文件内容")
    if len(data) > MAX_UPLOAD:
        raise PatchFailure("输入无效", f"{label}文件过大（{len(data)} 字节，上限 {MAX_UPLOAD} 字节）")
    return data


async def _prepare_job(
    base_file: UploadFile, patch_file: UploadFile, chars: str, locked: str
) -> tuple[bytes, bytes, list[str], set[int]]:
    base_data = await read_upload(base_file, "底库")
    patch_data = await read_upload(patch_file, "补字库")
    targets = parse_chars(chars)
    locked_set = parse_locked(locked)
    return base_data, patch_data, targets, locked_set


def _submit_from_upload(
    base_data: bytes,
    patch_data: bytes,
    targets: list[str],
    locked_set: set[int],
    base_file: UploadFile,
    patch_file: UploadFile,
) -> PatchJob:
    return job_manager.submit(
        base_data=base_data,
        patch_data=patch_data,
        chars=targets,
        locked=locked_set,
        base_name=base_file.filename or "",
        patch_name=patch_file.filename or "",
    )


# ------------------------------------------------------------------ 页面路由
@app.get("/", response_class=HTMLResponse)
async def index(mode_saved: Optional[str] = None) -> str:
    return page("修字台", render_home(mode_saved == "1"))


@app.post("/patch", response_class=HTMLResponse)
async def do_patch(
    base_file: UploadFile = File(...),
    patch_file: UploadFile = File(...),
    chars: str = Form(""),
    locked: str = Form(""),
) -> HTMLResponse:
    try:
        base_data, patch_data, targets, locked_set = await _prepare_job(
            base_file, patch_file, chars, locked
        )
    except PatchFailure as exc:
        return HTMLResponse(
            page("修补失败", render_failure(exc.category, exc.detail)), status_code=400
        )

    job = _submit_from_upload(base_data, patch_data, targets, locked_set, base_file, patch_file)
    # 等待工作线程把作业跑完（等待期间事件循环仍可响应切换开关等请求）
    await run_in_threadpool(job.wait)

    if job.status == "succeeded" and job.result is not None:
        last = app.state.last_result or {}
        filename = last.get("filename") or job.filename or f"patched_{job.id}.psf2"
        return HTMLResponse(
            page("修补成功", render_success(job.result, filename, job.id))
        )
    return HTMLResponse(
        page(
            "修补失败",
            render_failure(job.category or "内部错误", job.detail or "修补未完成"),
        ),
        status_code=400,
    )


@app.get("/download")
async def download() -> Response:
    last = app.state.last_result
    if last is None:
        return HTMLResponse(
            page("还没有成品", "<p class='err'>尚未生成过成品字库，请先在<a href='/'>修字台</a>完成一次修补。</p>"),
            status_code=404,
        )
    return Response(
        content=last["bytes"],
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{last["filename"]}"'},
    )


# ------------------------------------------------------------------ 实现开关
class ModeSwitchBody(BaseModel):
    mode: str


@app.get("/api/mode")
async def api_get_mode() -> JSONResponse:
    mode = mode_store.get()
    return JSONResponse(
        {"mode": mode, "label": IMPLEMENTATION_LABELS[mode], "history": mode_store.history()}
    )


@app.post("/api/mode")
async def api_set_mode(body: ModeSwitchBody) -> JSONResponse:
    try:
        entry = mode_store.set_mode(body.mode, reason="API 切换")
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "mode": mode_store.get(), "entry": entry})


@app.post("/mode")
async def set_mode_form(mode: str = Form(...)) -> Response:
    try:
        mode_store.set_mode(mode, reason="网页切换")
    except ValueError:
        return HTMLResponse(
            page(
                "切换失败",
                render_mode_panel(error=f"无法识别的实现：{esc(mode)}")
                + "<p><a href='/'>返回修字台</a></p>",
            ),
            status_code=400,
        )
    return RedirectResponse(url="/?mode_saved=1", status_code=303)


# ------------------------------------------------------------------ 作业 API / 页面
@app.post("/api/jobs")
async def create_job_api(
    base_file: UploadFile = File(...),
    patch_file: UploadFile = File(...),
    chars: str = Form(""),
    locked: str = Form(""),
) -> JSONResponse:
    """提交修补作业但不等待：返回 202 与作业描述，可用 /api/jobs/{id} 轮询。"""
    try:
        base_data, patch_data, targets, locked_set = await _prepare_job(
            base_file, patch_file, chars, locked
        )
    except PatchFailure as exc:
        return JSONResponse(
            {"ok": False, "category": exc.category, "detail": exc.detail}, status_code=400
        )
    job = _submit_from_upload(base_data, patch_data, targets, locked_set, base_file, patch_file)
    return JSONResponse(job.summary(), status_code=202)


@app.get("/api/jobs")
async def list_jobs_api(limit: int = 50) -> JSONResponse:
    return JSONResponse({"jobs": [j.summary() for j in job_manager.list_jobs(limit)]})


@app.get("/api/jobs/{job_id}")
async def get_job_api(job_id: str) -> JSONResponse:
    job = job_manager.get(job_id)
    if job is None:
        return JSONResponse({"error": "作业不存在"}, status_code=404)
    return JSONResponse(job.summary())


@app.get("/jobs", response_class=HTMLResponse)
async def jobs_index() -> str:
    return page("修补作业", render_jobs_page())


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_detail(job_id: str) -> HTMLResponse:
    job = job_manager.get(job_id)
    if job is None:
        return HTMLResponse(
            page("没有此作业", "<p class='err'>没有找到该修补作业。</p><p><a href='/jobs'>作业列表</a></p>"),
            status_code=404,
        )
    refresh = "1" if job.status in ("queued", "running") else None
    return HTMLResponse(page(f"作业 {job.id}", render_job_detail(job), refresh=refresh))


@app.get("/jobs/{job_id}/download")
async def job_download(job_id: str) -> Response:
    job = job_manager.get(job_id)
    if job is None or job.status != "succeeded" or job.result is None:
        return HTMLResponse(
            page("成品不可下载", "<p class='err'>该作业尚未成功完成，没有可下载的成品。</p>"
            "<p><a href='/jobs'>返回作业列表</a></p>"),
            status_code=404,
        )
    filename = job.filename or f"patched_{job.id}.psf2"
    return Response(
        content=job.result.font_bytes,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ------------------------------------------------------------------ 样库
@app.get("/samples", response_class=HTMLResponse)
async def samples_index() -> str:
    items = "".join(
        f"<li><a href='/samples/{esc(name)}'>{esc(name)}</a>：{esc(desc)}</li>"
        for name, desc in SAMPLE_FILES.items()
    )
    return page("样库目录", f"<h1>样库目录</h1><ul>{items}</ul><p><a href='/'>返回修字台</a></p>")


@app.get("/samples/{filename}")
async def sample_file(filename: str) -> Response:
    if filename not in SAMPLE_FILES:
        return HTMLResponse(
            page("没有此样库", f"<p class='err'>没有样库 {esc(filename)}。</p><p><a href='/samples'>样库目录</a></p>"),
            status_code=404,
        )
    path = SAMPLES_DIR / filename
    if not path.is_file():
        return HTMLResponse(
            page("样库缺失", f"<p class='err'>样库文件 {esc(filename)} 尚未生成，请运行 samples/make_samples.py。</p>"),
            status_code=404,
        )
    return FileResponse(path, media_type="application/octet-stream", filename=filename)


# ------------------------------------------------------------------ 页面渲染
def esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def impl_badge(implementation: Optional[str]) -> str:
    if not implementation:
        return "<span class='badge badge-unknown'>未知</span>"
    label = IMPLEMENTATION_LABELS.get(implementation, implementation)
    cls = "badge-fast" if implementation == IMPL_FAST else "badge-legacy"
    return f"<span class='badge {cls}'>{esc(label)}</span>"


def page(title: str, body: str, refresh: Optional[str] = None) -> str:
    refresh_meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    current_mode = mode_store.get()
    mode_label = IMPLEMENTATION_LABELS.get(current_mode, current_mode)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
{refresh_meta}
<title>{esc(title)} · 救援终端字库修字台</title>
<style>
body {{ font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; margin: 2rem auto; max-width: 60rem; padding: 0 1rem; color: #222; }}
h1 {{ border-bottom: 3px solid #2c5; padding-bottom: .3rem; }}
fieldset {{ margin: 1rem 0; border: 1px solid #bbb; border-radius: 6px; }}
label {{ display: block; margin: .5rem 0 .2rem; font-weight: bold; }}
input[type=text] {{ width: 100%; box-sizing: border-box; padding: .3rem; }}
button {{ padding: .5rem 2rem; font-size: 1rem; background: #2c5; color: #fff; border: 0; border-radius: 6px; cursor: pointer; }}
button.secondary {{ background: #667; }}
table {{ border-collapse: collapse; margin: .8rem 0; }}
th, td {{ border: 1px solid #bbb; padding: .3rem .8rem; text-align: left; }}
th {{ background: #eef7ee; }}
.err {{ color: #b00; font-weight: bold; }}
.ok {{ color: #270; font-weight: bold; }}
.note {{ color: #555; font-size: .92rem; }}
code {{ background: #f2f2f2; padding: 0 .3rem; border-radius: 3px; }}
nav a {{ margin-right: 1rem; }}
.badge {{ display: inline-block; padding: .1rem .6rem; border-radius: 999px; font-size: .85rem; font-weight: bold; }}
.badge-fast {{ background: #e3f6e8; color: #146c2e; border: 1px solid #2c5; }}
.badge-legacy {{ background: #f0eefc; color: #4338ca; border: 1px solid #6366f1; }}
.badge-unknown {{ background: #eee; color: #555; border: 1px solid #aaa; }}
.banner {{ padding: .6rem 1rem; border-radius: 6px; margin: 1rem 0; }}
.banner-ok {{ background: #e3f6e8; border: 1px solid #2c5; color: #146c2e; }}
.mode-panel {{ background: #f7f9ff; border: 1px solid #b9c4f5; border-radius: 8px; padding: .8rem 1.2rem; margin: 1rem 0; }}
.mode-panel form {{ display: inline; }}
.mode-panel input[type=radio] {{ margin-right: .3rem; }}
.status-queued {{ color: #8a6d00; font-weight: bold; }}
.status-running {{ color: #0b5cad; font-weight: bold; }}
.status-succeeded {{ color: #146c2e; font-weight: bold; }}
.status-failed {{ color: #b00; font-weight: bold; }}
</style>
</head>
<body>
<nav><a href="/">修字台</a><a href="/download">下载当前成品</a><a href="/jobs">修补作业</a><a href="/samples">样库目录</a>
<span class="note">当前实现：{impl_badge(current_mode)}</span></nav>
{body}
</body>
</html>"""


def render_mode_panel(error: Optional[str] = None, saved: bool = False) -> str:
    mode = mode_store.get()
    err_html = f"<p class='err'>{esc(error)}</p>" if error else ""
    saved_html = (
        "<div class='banner banner-ok'>实现切换已生效：此后派发的修补按新实现处理；"
        "已经在途的作业仍按派发时绑定的实现跑完，结果页会标注实际实现。</div>"
        if saved
        else ""
    )
    return f"""<div class="mode-panel" id="mode">
<h2 style="border:0;margin:.2rem 0;">字位分配实现</h2>
{saved_html}{err_html}
<p class="note">同一上传与参数下，加速实现与原实现产出的 PSF2 逐字节相同、拒收原因一致。
切换只改本进程内存开关，<b>无需重启 Web 进程</b>，也不必等待在途修补结束。</p>
<form method="post" action="/mode">
<label style="font-weight:normal;"><input type="radio" name="mode" value="{IMPL_FAST}"{' checked' if mode == IMPL_FAST else ''}>
<b>加速字位分配</b>（fast，默认；大量别名共用字位时显著更快）</label>
<label style="font-weight:normal;"><input type="radio" name="mode" value="{IMPL_LEGACY}"{' checked' if mode == IMPL_LEGACY else ''}>
<b>退回原实现</b>（legacy，最初的列表扫描分配，保留为回退路径）</label>
<p><button type="submit">应用切换</button></p>
</form>
</div>"""


def last_result_block() -> str:
    last = app.state.last_result
    if last is None:
        return "<p class='note'>当前没有可下载的成品。</p>"
    r: PatchResult = last["stats"]
    impl = last.get("implementation", r.implementation)
    return f"""<h2>当前成品</h2>
<p>生成时间：{esc(last['time'])}　实际交付实现：{impl_badge(impl)}　<a href="/download">下载 {esc(last['filename'])}</a></p>
<table>
<tr><th>换字字符数</th><th>改位字符数</th><th>空位数</th><th>共用字位数</th><th>锁定字位数</th></tr>
<tr><td>{r.replaced}</td><td>{r.moved}</td><td>{r.free_positions}</td><td>{r.shared_positions}</td><td>{len(r.locked)}</td></tr>
</table>"""


def moves_table(result: PatchResult) -> str:
    rows = "".join(
        f"<tr><td>{esc(m.char)}</td><td>U+{ord(m.char):04X}</td>"
        f"<td>{m.old_pos}</td><td>{m.new_pos}</td></tr>"
        for m in result.moves[:100]
    )
    return (
        f"""<h2>改位明细（前 {min(len(result.moves), 100)} 条）</h2>
<table><tr><th>字符</th><th>码位</th><th>原字位</th><th>新字位</th></tr>{rows}</table>"""
        if result.moves
        else "<p class='note'>没有字符改动字位。</p>"
    )


def render_home(mode_saved: bool = False) -> str:
    sample_links = "".join(
        f"<li><a href='/samples/{esc(name)}'>{esc(name)}</a>：{esc(desc)}</li>"
        for name, desc in SAMPLE_FILES.items()
    )
    return f"""<h1>救援终端字库修字台</h1>
<p>旧工具按字位画图标，新菜单按 Unicode 取字。上传底库与补字库，选中字符换用补字库的点阵，
其余字符照旧，锁定字位原样保留；相同点阵自动共用字位，腾得出位置就能完成修补。</p>
{render_mode_panel(saved=mode_saved)}
<form method="post" action="/patch" enctype="multipart/form-data">
<fieldset><legend>字库（只收 16×16 点阵、256 字位、单字符映射的 PSF2）</legend>
<label>底库（.psf2）</label><input type="file" name="base_file" required>
<label>补字库（.psf2）</label><input type="file" name="patch_file" required>
</fieldset>
<fieldset><legend>修补参数</legend>
<label>要换的字符（直接键入，空白和逗号只作分隔）</label>
<input type="text" name="chars" placeholder="例如：春夏秋冬">
<label>旧工具锁定的字位（0~255，支持 0x 十六进制与 a-b 区间）</label>
<input type="text" name="locked" placeholder="例如：0, 7, 0x20, 64-79">
</fieldset>
<button type="submit">开始修补</button>
</form>
<h2>拒收与报错</h2>
<p class="note">坏魔数、截断、无效映射、规格不符（非 16×16 / 非 256 字位 / 缺映射表）、缺字、
装不下都会报出原因；修补失败不影响已生成的成品，上一份成品仍可下载。</p>
<h2>样库</h2>
<ul>{sample_links}</ul>
{last_result_block()}"""


def render_success(result: PatchResult, filename: str, job_id: Optional[str] = None) -> str:
    job_link = f"<p class='note'>作业记录：<a href='/jobs/{esc(job_id)}'>{esc(job_id)}</a></p>" if job_id else ""
    return f"""<h1 class='ok'>修补成功</h1>
<p>实际交付所用实现：{impl_badge(result.implementation)}</p>
<table>
<tr><th>换字字符数</th><td>{result.replaced}</td></tr>
<tr><th>改位字符数</th><td>{result.moved}</td></tr>
<tr><th>空位数</th><td>{result.free_positions}</td></tr>
<tr><th>共用字位数</th><td>{result.shared_positions}</td></tr>
<tr><th>锁定字位</th><td>{esc("、".join(map(str, result.locked)) or "无")}</td></tr>
</table>
<p><a href="/download"><button>下载成品 {esc(filename)}</button></a></p>
<p class='note'>成品仍是 16×16、256 字位、单字符映射的 PSF2，可再作底库继续修补；
按字位和按字符读回的点阵均已通过本次修补校验。加速与原实现对同一参数产出逐字节相同的成品。</p>
{job_link}
{moves_table(result)}
<p><a href="/">返回修字台</a></p>"""


def render_failure(category: str, detail: str) -> str:
    last = app.state.last_result
    keep = (
        f"<p>上一份成品仍可下载：<a href='/download'>{esc(last['filename'])}</a>"
        f"（{esc(last['time'])}，{impl_badge(last.get('implementation'))}）</p>"
        if last
        else "<p class='note'>尚没有生成过成品。</p>"
    )
    return f"""<h1 class='err'>修补失败：{esc(category)}</h1>
<p class='err'>{esc(detail)}</p>
{keep}
<p><a href="/">返回修字台</a></p>"""


def _status_text(status: str) -> str:
    return {"queued": "排队中", "running": "修补中", "succeeded": "成功", "failed": "失败"}.get(
        status, status
    )


def render_jobs_page() -> str:
    jobs = job_manager.list_jobs(50)
    if not jobs:
        return "<h1>修补作业</h1><p class='note'>还没有作业记录。去<a href='/'>修字台</a>提交一次修补吧。</p>"
    rows = ""
    for j in jobs:
        dur = f"{j.duration_ms():.0f} ms" if j.duration_ms() is not None else "—"
        impl = impl_badge(j.implementation) if j.implementation else "—"
        rows += (
            f"<tr><td><a href='/jobs/{esc(j.id)}'>{esc(j.id)}</a></td>"
            f"<td class='status-{j.status}'>{_status_text(j.status)}</td>"
            f"<td>{impl}</td><td>{impl_badge(j.mode_at_submit)}</td>"
            f"<td>{len(j.chars)}</td><td>{dur}</td></tr>"
        )
    return f"""<h1>修补作业</h1>
<p class='note'>作业在 FIFO 队列中单线程派发；“派发实现”是工作线程开始处理时读取的开关，
即该作业实际交付所用的实现。本页每 2 秒自动刷新。</p>
<table><tr><th>作业</th><th>状态</th><th>派发实现</th><th>提交时开关</th><th>目标字数</th><th>处理耗时</th></tr>
{rows}</table>
<p><a href='/'>返回修字台</a></p>"""


def _fmt_clock(ts: Optional[float], with_ms: bool = False) -> str:
    if ts is None:
        return "—"
    fmt = "%Y-%m-%d %H:%M:%S.%f" if with_ms else "%Y-%m-%d %H:%M:%S"
    return datetime.fromtimestamp(ts).strftime(fmt)[:-3] if with_ms else datetime.fromtimestamp(ts).strftime(fmt)


def render_job_detail(job: PatchJob) -> str:
    if job.started_at is not None:
        timeline = (
            f"<p class='note'>创建：{_fmt_clock(job.created_at, True)}　"
            f"开始：{_fmt_clock(job.started_at, True)}　"
            f"完成：{_fmt_clock(job.finished_at, True)}　"
            f"处理耗时：{job.duration_ms():.1f} ms</p>"
        )
    else:
        timeline = (
            f"<p class='note'>作业已排队，等待工作线程派发"
            f"（提交时开关：{esc(job.mode_at_submit)}）。</p>"
        )
    head = f"""<h1>作业 {esc(job.id)}</h1>
<table>
<tr><th>状态</th><td class='status-{job.status}'>{_status_text(job.status)}</td></tr>
<tr><th>实际交付实现</th><td>{impl_badge(job.implementation) if job.implementation else '派发时绑定'}</td></tr>
<tr><th>提交时开关</th><td>{impl_badge(job.mode_at_submit)}</td></tr>
<tr><th>底库 / 补字库</th><td>{esc(job.base_name or '—')} ／ {esc(job.patch_name or '—')}</td></tr>
<tr><th>目标字符数</th><td>{len(job.chars)}</td></tr>
<tr><th>锁定字位</th><td>{esc("、".join(map(str, job.locked)) or "无")}</td></tr>
</table>
{timeline}"""
    nav_links = "<p><a href='/jobs'>返回作业列表</a>　<a href='/'>返回修字台</a></p>"
    if job.status == "succeeded" and job.result is not None:
        r = job.result
        return head + f"""
<p class='ok'>修补成功：换字 {r.replaced} 个，改位 {r.moved} 个，空位 {r.free_positions} 个，共用字位 {r.shared_positions} 个。</p>
<p><a href='/jobs/{esc(job.id)}/download'><button>下载本作业成品 {esc(job.filename or '')}</button></a></p>
<p class='note'>本页标注的实现就是该作业实际交付所用的实现；在途期间切换开关不影响本作业。</p>
{moves_table(r)}
{nav_links}"""
    if job.status == "failed":
        last = app.state.last_result
        keep = (
            f"<p>最近成功成品仍可下载：<a href='/download'>{esc(last['filename'])}</a></p>"
            if last
            else "<p class='note'>尚没有成功成品。</p>"
        )
        return head + (
            f"<h2 class='err'>修补失败：{esc(job.category or '内部错误')}</h2>"
            f"<p class='err'>{esc(job.detail or '')}</p>{keep}{nav_links}"
        )
    return head + (
        "<p class='note'>作业尚未完成，本页每秒自动刷新；无需重新上传，完成后本页会显示结果与实际实现。</p>"
        + nav_links
    )
