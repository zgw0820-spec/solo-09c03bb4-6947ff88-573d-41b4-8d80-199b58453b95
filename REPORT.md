# 修字台加速与回退交付报告

任务：大量字符共用一个字位时修字变慢 —— 用 cProfile 定位并加速字位分配；
保证同参数加速前后 PSF2 逐字节相同、拒收原因一致；网页可切换加速/原实现且
免重启；回退不等在途、排队中未派发的加速作业按原实现交付、在途作业结果页
标注实际实现；失败仍可下载最近成品；交付可启动的 Docker Compose 与含大量
别名的样库；报告同机两路耗时并演示回退与在途完成时机；收尾自测。

## 一、完成内容

### 1. cProfile 定位瓶颈（有产物）

用 `scripts/bench_patch.py` 对 `samples/aliases.psf2`（**20000 个 CJK 扩展 B
区字符 U+20000–U+24E1F 全部映射到 0 号字位、共用同一点阵**；1–255 号字位为
U+4E00–U+4EFF）+ `samples/patch.psf2`、参数 `chars=['一']`（U+4E00 在别名库
1 号字位）、不锁定字位做 cProfile：

- 原实现热点为 `app/patcher.py` 分配阶段的生成器
  `all(c in members for c in base.pos_chars[p])`（原 `patch_font` 第 120 行）：
  **该生成器自身 3.83 s / 总 3.98 s，占 96%**（`reports/cprofile_legacy.txt`）。
- 根因：`members` 是列表，`c in members` 是 O(成员数) 线性查找；别名组在
  “整组留在原位”判定中要对原字位的全部别名逐个做列表包含判断，整轮退化为
  O(N²)（2 万别名 ≈ 2 亿次量级比较）。其次 `member_positions.count(p)`
  对每个候选字位重复扫描成员表。

### 2. 加速字位分配（决策不变、产出逐字节相同）

`app/patcher.py` 现在提供两套实现：

- `patch_font_legacy`：**原实现原样保留**（含原有列表扫描与所有报错文案），
  作为网页回退路径；
- `patch_font_fast`：同规则、同顺序、同 tie-break 的加速版：
  - 组成员改用 `set(members)`，原位校验 `all(c in member_set ...)` 为 O(1)；
  - 分组时顺带预算每组 `min(ord)`，不再重复 `min()` 生成器；
  - 递延分配阶段把 `member_positions.count(p)` 预算为 `home_counts` 字典，
    候选与 `max(key=(count, -p))` 裁决完全等价；
  - 仍按编号升序扫描存活字位（`pool` 列表 + `remove`），分配决策与原实现
    一一对应；锁定阶段、分组顺序、结果排序、`build()` 序列化与 `verify_patch`
    回读校验全部共用同一套逻辑。
- `PatchResult` 新增 `implementation` 字段标注实际交付实现；
  `patch_font(..., implementation=...)` 为分发入口，默认 `fast`。

等价性由两层保证：

- `tests/test_fast_equivalence.py`（42 个新测试中的一部分）：24 组随机
  别名布局对拍 + 6 组大别名组 + 交付样库实测，比较 `font_bytes`、全部统计与
  改位明细；拒收用例比较 `(category, detail)` 完全一致（锁定越界、缺字、
  装不下、未知实现）；
- `scripts/bench_patch.py` 对交付样库断言两套实现字节相同、统计相同。

### 3. 网页开关、免重启与在途语义

新增 `app/runtime.py`：

- `ModeStore`：线程安全开关（`fast` 默认 / `legacy`），带切换历史；只改内存，
  **Web 进程无需重启**。
- `JobManager`：FIFO 作业队列 + 单工作线程；`POST /patch` 与 `POST /api/jobs`
  都把上传与参数封装成 `PatchJob` 入队，工作线程在**派发瞬间**读取开关并绑定
  `job.implementation`，随后调用对应实现；作业记录含提交时开关、派发实现、
  状态、开始/完成时刻、耗时、拒收分类与明细、结果。

语义边界（与任务逐条对应）：

| 要求 | 实现与验证 |
| --- | --- |
| 网页可启用加速/退回原实现、免重启 | 首页“字位分配实现”面板单选 + `POST /mode`（303 回首页带提示）；另有 `GET/POST /api/mode`；导航栏常驻当前实现徽章 |
| 回退不等在途结束 | 切换只置标志；演示中切换往返 **1.0 / 21.8 / 26.4 ms**，当时 legacy 重作业要跑 3.4–6.3 s |
| 回退后新请求按原实现 | 派发时读当前开关；演示 N1 与自动化用例均断言 `implementation=legacy` |
| 当时尚未发布（排队未派发）的加速修补按原实现交付 | 演示 Fq：fast 状态提交→排队→回退 legacy 后才派发，记录 `implementation=legacy`、耗时 3917 ms（确走 O(N²) 原路径），与同参数 L0 字节相同；`test_queued_job_uses_mode_at_dispatch_after_rollback` 用线程屏障确定性复现 |
| 在途修补无需重新上传、结果页标明实际实现 | 作业不重做上传；`/patch` 成功页、`/jobs/{id}` 作业页、`/api/jobs/{id}`、`/jobs/{id}/download` 均带实现徽章；L0 跨两次切换仍按 legacy 完成并标注 |
| 失败仍可下载最近成功成品 | 成功作业经 `publish_job` 更新 `app.state.last_result`（发布先于终态唤醒）；失败不覆盖；`/download` 与既有 `test_previous_result_survives_failure` 等继续通过，演示中截断拒收后 `/download` 哈希仍等于最近成功 F1 |

新增页面/接口：`/jobs`（列表，2 s 自动刷新）、`/jobs/{id}`（详情，排队/
运行中 1 s 刷新）、`/jobs/{id}/download`（本作业成品）、`POST /api/jobs`
（multipart，202 + JSON）、`GET /api/jobs`、`GET /api/jobs/{id}`。
原 `/`、`/patch`、`/download`、`/samples*` 的请求/响应形态与中文文案保持兼容，
原有 46 个测试未改一行全部通过。

### 4. 大量别名样库

`samples/make_samples.py` 新增确定性 `make_aliases()` 并生成
`samples/aliases.psf2`（109,244 字节，≤ 网页 1 MiB 上传上限；当前修字台
解析器可直接读取：合法 PSF2 头、256 字位、16×16、单字符 UTF-8 映射、
无重复字符）。已加入 `SAMPLE_FILES`、首页样库列表与 `/samples/` 目录，
可经页面下载、可直接上传修补。重新生成脚本时原有五个样库 md5 不变
（已逐个 `md5sum -c` 验证）。

### 5. Docker Compose 交付

- `docker-compose.yml`：`fontpatch` 服务，`build: .`、镜像
  `rescue-fontpatch:latest`、`8000:8000`、`restart: unless-stopped`，
  新增基于容器内 Python 的 `/api/mode` healthcheck；
- `Dockerfile`：python:3.12-slim，装 `requirements.txt`（fastapi /
  uvicorn[standard] / python-multipart），拷贝 `app/ samples/ scripts/`，
  启动 `uvicorn app.main:app --host 0.0.0.0 --port 8000`；
- `.dockerignore` 已排除 `.venv/`、`tests/`、`.git`、缓存。
- Compose YAML 已用 PyYAML 解析校验；依赖版本在本机 venv（Python 3.11）
  安装成功，服务以同一 uvicorn 命令实测通过。

### 6. 自测与演示产物

- `pytest`：**88 passed**（原 46 + 新增 42；日志 `reports/pytest.txt`）。
- `samples/e2e_check.py` 对运行中的服务全项通过（换字回读、成品再作底库、
  共享字位腾 4 空位、四类拒收、失败后旧成品可下载）。
- `scripts/bench_patch.py`：cProfile 双报告 + `reports/bench_results.json`。
- `scripts/demo_rollback.py` 对运行中的 uvicorn 完整编排并逐条断言，
  **退出码 0**，转录 `reports/demo_rollback.log`。

## 二、实测结果（同机，8 核 / Python 3.11.2 / Linux，单线程修补）

基准参数：`aliases.psf2`（0 号字位 20000 别名）+ `patch.psf2`，
`chars=['一']`，`locked=[]`；计时为 `patch_font` 全流程（含生成与回读校验，
字库预先解析，解析一次性 27 ms 不计入）。

| 实现 | 最少 | 中位 | 平均 | 次数 | cProfile 墙钟 |
| --- | --- | --- | --- | --- | --- |
| 原实现 legacy | 3576.9 ms | **3626.9 ms** | 3720.7 ms | 3 | 3.748 s |
| 加速 fast | 59.3 ms | **69.9 ms** | 72.4 ms | 7 | 0.154 s |

中位加速比 **51.9×**（最快口径 60.3×）。两套实现成品均为 109,244 字节，
SHA-256 同为
`d76045266ba8ca285003baadca852efd46a317b29eca6ef76114a2f3681a334b`，
统计/改位明细一致。

服务器侧回退演示（`reports/demo_rollback.log`，2026-12-09 01:10 本机）：

- 切换接口往返：置 legacy 1.0 ms；L0 在途时置 fast 21.8 ms；回退 legacy
  26.4 ms —— 均远早于在途作业完成；
- 在途作业 L0（legacy 绑定）：01:10:25 开始 → 01:10:29 完成，处理 **3405 ms**，
  结果页标注“原始字位分配（legacy）”；
- 排队作业 Fq（fast 状态提交、回退后派发）：实际 legacy，
  01:10:29 → 01:10:33，处理 **3917 ms**，与 L0 成品哈希相同；
- 回退后新请求 N1（`base.psf2` + `patch.psf2`，`一丁丂七`，锁 `200,0xC7`）：
  legacy，6 ms 成功；
- 加速作业 F1（同别名参数）：fast，**86 ms**，结果页标注“加速字位分配（fast）”；
  L0 / Fq / F1 三份成品哈希均为 `d76045266ba8ca28…`；
- 截断样例作业拒收分类 `截断`（明细与原实现一致），随后 `GET /download`
  内容哈希等于 F1；传统表单 `POST /patch`（fast）返回 200 成功页且含
  “加速字位分配”标注，下载成品哈希仍为基准值。

## 三、改动文件清单

新增：

- `app/runtime.py` —— `ModeStore`、`PatchJob`、`JobManager`（队列 + 派发绑定）
- `scripts/bench_patch.py` —— cProfile 定位与两路计时/等价断言
- `scripts/demo_rollback.py` —— 回退/在途/排队语义 HTTP 演示
- `tests/test_fast_equivalence.py` —— 双实现对拍与拒收 parity（28 个用例）
- `tests/test_runtime_modes.py` —— 开关 API/表单、队列绑定、作业页与失败保成品（14 个用例）
- `samples/aliases.psf2` —— 2 万别名样库（生成器见下）
- `reports/` —— `cprofile_legacy.txt`、`cprofile_fast.txt`、
  `bench_results.json`、`demo_rollback.log`、`pytest.txt`
- `REPORT.md` —— 本报告

修改：

- `app/patcher.py` —— 原 `patch_font` 原样保留为 `patch_font_legacy`；
  新增 `patch_font_fast` 与实现分发；`PatchResult` 增加 `implementation`
- `app/main.py` —— 接入作业队列与开关；新增 `/mode`、`/api/mode`、
  `/api/jobs*`、`/jobs*` 路由与页面；成功/失败/作业页标注实现；
  首页加切换面板与别名样例；`/patch` 改为提交作业并等待结果
- `samples/make_samples.py` —— 新增 `make_aliases()`（既有样库输出不变）
- `Dockerfile` —— 拷贝 `scripts/`，增加 HEALTHCHECK
- `docker-compose.yml` —— 增加 healthcheck
- `README.md` —— 加速/回退说明、样库、语义、接口、实测与复现命令

未改动：`app/psf2.py`（格式解析/生成与全部校验原封不动）、
`tests/test_api.py`、`tests/test_patcher.py`、`tests/test_psf2.py`、
`samples/e2e_check.py`、`conftest.py`、`requirements*.txt`。

## 四、余项与环境说明

1. **本机没有 Docker 守护进程**（环境内无 `docker`/`podman` 二进制与
   `/var/run/docker.sock`，且当前用户无 root），因此未能在此环境实际执行
   `docker compose build/up`；已做到：Compose YAML 校验通过、Dockerfile 指令
   与依赖按官方镜像写法核对、同一代码用 `.venv`（Python 3.11 + 锁定依赖）
   以 `uvicorn app.main:app` 完整跑通 88 个测试、e2e 与演示。交付环境装有
   Docker 时按 README `docker compose up --build` 即可启动；容器内可用
   `docker compose exec fontpatch python scripts/demo_rollback.py` 复现演示。
2. 性能绝对值随机器负载变化（本次演示中 legacy 别名作业在服务器线程里为
   3.4–6.3 s，基准脚本独立进程中位 3.63 s）；加速比量级（约 50–70×）与
   字节一致性是稳定结论。
3. 开关状态与成品仍为进程内存态（沿用原设计的已知限制）：容器重启后开关
   回到默认 `fast`、“上一份成品”清空；作业记录最多保留 100 条。
4. 队列单工作线程串行处理修补（符合内网单进程定位）；重型 legacy 作业会让
   后续作业排队，但切换/查询/页面请求不受阻塞，且排队作业的实现按派发时
   开关绑定——这正是本次语义演示所依赖的行为。
5. 未做鉴权与并发限流（原 README 已声明仅供救援终端内网使用）；如需多用户
   部署，建议在 Compose 前加反向代理与访问控制。

## 五、复现命令

```bash
pip install -r requirements-dev.txt          # 或 uv venv && uv pip install -r requirements.txt -r requirements-dev.txt
python samples/make_samples.py              # 重新生成全部样库（确定性）
pytest -q                                   # 88 passed
python scripts/bench_patch.py               # 生成 reports/cprofile_*.txt 与 bench_results.json
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
python samples/e2e_check.py                 # 原有端到端实测
python scripts/demo_rollback.py             # 回退/在途/排队语义演示（退出码 0）
docker compose up --build                   # 交付的容器化启动方式
```
