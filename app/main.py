"""救援终端字库修字台：FastAPI 修字页。

旧工具按字位画图标，新菜单按 Unicode 取字。本页上传底库与补字库
（只收 16×16 点阵、256 字位、单字符映射的 PSF2），把选中字符的点阵
换成补字库里的点阵，锁定字位原样保留，相同点阵共用字位。
"""
from __future__ import annotations

import html
import re
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response

from .patcher import PatchFailure, PatchResult, patch_font
from .psf2 import FontFormatError, Psf2Font

MAX_UPLOAD = 1 << 20  # 单个上传文件上限 1 MiB（正常 PSF2 约 8.7 KiB）
SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"
SAMPLE_FILES = {
    "base.psf2": "底库样例（U+4E00–U+4EFF，256 字位，点阵两两不同）",
    "patch.psf2": "补字库样例（前 32 字位为 U+4E00–U+4E1F 的新点阵）",
    "shared.psf2": "共享字位样例（10–13、20–21 号字位点阵重复，修补后腾出 4 个空位）",
    "truncated.psf2": "截断样例（点阵数据中途被截断，用于验证拒收）",
    "badmagic.psf2": "坏魔数样例（用于验证拒收）",
}

app = FastAPI(title="救援终端字库修字台")
app.state.last_result = None  # 上一份成品：{"bytes", "filename", "time", "stats"}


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


# ------------------------------------------------------------------ 路由
@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return page("修字台", render_home())


@app.post("/patch", response_class=HTMLResponse)
async def do_patch(
    base_file: UploadFile = File(...),
    patch_file: UploadFile = File(...),
    chars: str = Form(""),
    locked: str = Form(""),
) -> HTMLResponse:
    try:
        base_data = await read_upload(base_file, "底库")
        patch_data = await read_upload(patch_file, "补字库")
        base = Psf2Font.parse(base_data, name=f"底库 {base_file.filename or ''}".strip())
        patch = Psf2Font.parse(patch_data, name=f"补字库 {patch_file.filename or ''}".strip())
        targets = parse_chars(chars)
        locked_set = parse_locked(locked)
        result = patch_font(base, patch, targets, locked_set)
    except (FontFormatError, PatchFailure) as exc:
        return HTMLResponse(page("修补失败", render_failure(exc.category, exc.detail)), status_code=400)

    now = datetime.now()
    filename = f"patched_{now:%Y%m%d_%H%M%S}.psf2"
    app.state.last_result = {
        "bytes": result.font_bytes,
        "filename": filename,
        "time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "stats": result,
    }
    return HTMLResponse(page("修补成功", render_success(result, filename)))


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


async def read_upload(upload: UploadFile, label: str) -> bytes:
    data = await upload.read()
    if not data:
        raise PatchFailure("输入无效", f"{label}没有收到文件内容")
    if len(data) > MAX_UPLOAD:
        raise PatchFailure("输入无效", f"{label}文件过大（{len(data)} 字节，上限 {MAX_UPLOAD} 字节）")
    return data


# ------------------------------------------------------------------ 页面渲染
def esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{esc(title)} · 救援终端字库修字台</title>
<style>
body {{ font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; margin: 2rem auto; max-width: 60rem; padding: 0 1rem; color: #222; }}
h1 {{ border-bottom: 3px solid #2c5; padding-bottom: .3rem; }}
fieldset {{ margin: 1rem 0; border: 1px solid #bbb; border-radius: 6px; }}
label {{ display: block; margin: .5rem 0 .2rem; font-weight: bold; }}
input[type=text] {{ width: 100%; box-sizing: border-box; padding: .3rem; }}
button {{ padding: .5rem 2rem; font-size: 1rem; background: #2c5; color: #fff; border: 0; border-radius: 6px; cursor: pointer; }}
table {{ border-collapse: collapse; margin: .8rem 0; }}
th, td {{ border: 1px solid #bbb; padding: .3rem .8rem; text-align: left; }}
th {{ background: #eef7ee; }}
.err {{ color: #b00; font-weight: bold; }}
.ok {{ color: #270; font-weight: bold; }}
.note {{ color: #555; font-size: .92rem; }}
code {{ background: #f2f2f2; padding: 0 .3rem; border-radius: 3px; }}
nav a {{ margin-right: 1rem; }}
</style>
</head>
<body>
<nav><a href="/">修字台</a><a href="/download">下载当前成品</a><a href="/samples">样库目录</a></nav>
{body}
</body>
</html>"""


def last_result_block() -> str:
    last = app.state.last_result
    if last is None:
        return "<p class='note'>当前没有可下载的成品。</p>"
    r: PatchResult = last["stats"]
    return f"""<h2>当前成品</h2>
<p>生成时间：{esc(last['time'])}　<a href="/download">下载 {esc(last['filename'])}</a></p>
<table>
<tr><th>换字字符数</th><th>改位字符数</th><th>空位数</th><th>共用字位数</th><th>锁定字位数</th></tr>
<tr><td>{r.replaced}</td><td>{r.moved}</td><td>{r.free_positions}</td><td>{r.shared_positions}</td><td>{len(r.locked)}</td></tr>
</table>"""


def render_home() -> str:
    return f"""<h1>救援终端字库修字台</h1>
<p>旧工具按字位画图标，新菜单按 Unicode 取字。上传底库与补字库，选中字符换用补字库的点阵，
其余字符照旧，锁定字位原样保留；相同点阵自动共用字位，腾得出位置就能完成修补。</p>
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
<ul>
<li><a href="/samples/base.psf2">base.psf2</a>：底库样例（U+4E00–U+4EFF，256 字位）</li>
<li><a href="/samples/patch.psf2">patch.psf2</a>：补字库样例（前 32 字位为 U+4E00–U+4E1F 的新点阵）</li>
<li><a href="/samples/shared.psf2">shared.psf2</a>：共享字位样例（多字位点阵重复，修补后可腾出空位）</li>
<li><a href="/samples/truncated.psf2">truncated.psf2</a>：截断样例（点阵数据被截断，用于验证拒收）</li>
<li><a href="/samples/badmagic.psf2">badmagic.psf2</a>：坏魔数样例（用于验证拒收）</li>
</ul>
{last_result_block()}"""


def render_success(result: PatchResult, filename: str) -> str:
    rows = "".join(
        f"<tr><td>{esc(m.char)}</td><td>U+{ord(m.char):04X}</td>"
        f"<td>{m.old_pos}</td><td>{m.new_pos}</td></tr>"
        for m in result.moves[:100]
    )
    moves_table = (
        f"""<h2>改位明细（前 {min(len(result.moves), 100)} 条）</h2>
<table><tr><th>字符</th><th>码位</th><th>原字位</th><th>新字位</th></tr>{rows}</table>"""
        if result.moves
        else "<p class='note'>没有字符改动字位。</p>"
    )
    locked_text = "、".join(map(str, result.locked)) if result.locked else "无"
    return f"""<h1 class='ok'>修补成功</h1>
<table>
<tr><th>换字字符数</th><td>{result.replaced}</td></tr>
<tr><th>改位字符数</th><td>{result.moved}</td></tr>
<tr><th>空位数</th><td>{result.free_positions}</td></tr>
<tr><th>共用字位数</th><td>{result.shared_positions}</td></tr>
<tr><th>锁定字位</th><td>{esc(locked_text)}</td></tr>
</table>
<p><a href="/download"><button>下载成品 {esc(filename)}</button></a></p>
<p class='note'>成品仍是 16×16、256 字位、单字符映射的 PSF2，可再作底库继续修补；
按字位和按字符读回的点阵均已通过本次修补校验。</p>
{moves_table}
<p><a href="/">返回修字台</a></p>"""


def render_failure(category: str, detail: str) -> str:
    last = app.state.last_result
    keep = (
        f"<p>上一份成品仍可下载：<a href='/download'>{esc(last['filename'])}</a>（{esc(last['time'])}）</p>"
        if last
        else "<p class='note'>尚没有生成过成品。</p>"
    )
    return f"""<h1 class='err'>修补失败：{esc(category)}</h1>
<p class='err'>{esc(detail)}</p>
{keep}
<p><a href="/">返回修字台</a></p>"""
