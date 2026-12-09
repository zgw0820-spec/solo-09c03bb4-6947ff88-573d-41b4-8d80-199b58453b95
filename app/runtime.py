"""运行时状态：实现开关（feature flag）与修补作业队列。

语义（对应修字台的回退要求）：

- 网页/API 可在 ``fast``（加速字位分配）与 ``legacy``（原实现）之间切换，
  只改内存状态，Web 进程无需重启；切换立即生效，不等在途作业。
- 每个修补作业在**被工作线程取出、开始执行的那一刻**读取当前开关并绑定
  实际使用的实现（dispatch-time snapshot）：
  - 已经在跑的作业（在途）继续用绑定时的实现跑完，结果页如实标注；
  - 还在队列里、尚未开始的作业，若期间发生回退，派发时读到新开关，
    因而按回退后的原实现交付；
  - 切换之后新提交的作业自然也按新开关派发。
- 单工作线程 FIFO 队列让“排队中”的作业可被观察、可被演示；修补是
  CPU 密集型，串行也与本工具“内网单进程”的定位一致。
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

from .patcher import (
    IMPL_FAST,
    IMPL_LEGACY,
    PatchFailure,
    PatchResult,
    patch_font_fast,
    patch_font_legacy,
)
from .psf2 import FontFormatError, Psf2Font

VALID_MODES = (IMPL_FAST, IMPL_LEGACY)


class ModeStore:
    """线程安全的实现开关，保留切换历史供状态页与演示脚本读取。"""

    def __init__(self, initial: str = IMPL_FAST) -> None:
        if initial not in VALID_MODES:
            raise ValueError(f"未知实现模式：{initial!r}")
        self._mode = initial
        self._lock = threading.Lock()
        self._history: list[dict[str, object]] = [
            {"at": time.time(), "from": None, "to": initial, "reason": "启动默认"}
        ]

    def get(self) -> str:
        with self._lock:
            return self._mode

    def set_mode(self, mode: str, reason: str = "网页切换") -> dict[str, object]:
        if mode not in VALID_MODES:
            raise ValueError(f"未知实现模式：{mode!r}（只支持 {VALID_MODES}）")
        with self._lock:
            old = self._mode
            entry = {"at": time.time(), "from": old, "to": mode, "reason": reason}
            if old != mode:
                self._mode = mode
                self._history.append(entry)
                if len(self._history) > 50:
                    self._history = self._history[-50:]
            return entry

    def history(self) -> list[dict[str, object]]:
        with self._lock:
            return list(self._history)


@dataclass
class PatchJob:
    id: str
    created_at: float
    mode_at_submit: str          # 提交那一刻的开关（仅作记录）
    chars: list[str]             # 去重保序后的目标字符
    locked: list[int]            # 排序后的锁定字位
    base_name: str
    patch_name: str
    base_data: bytes = field(repr=False, default=b"")
    patch_data: bytes = field(repr=False, default=b"")
    status: str = "queued"       # queued | running | succeeded | failed
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    implementation: Optional[str] = None  # 派发时绑定，即实际交付实现
    category: Optional[str] = None
    detail: Optional[str] = None
    result: Optional[PatchResult] = None
    filename: Optional[str] = None       # 发布成品时的下载文件名
    published_at: Optional[str] = None  # 发布时间（字符串）
    done: threading.Event = field(default_factory=threading.Event, repr=False)

    def duration_ms(self) -> Optional[float]:
        if self.started_at is None or self.finished_at is None:
            return None
        return (self.finished_at - self.started_at) * 1000.0

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self.done.wait(timeout)

    def summary(self) -> dict[str, object]:
        return {
            "id": self.id,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms(),
            "mode_at_submit": self.mode_at_submit,
            "implementation": self.implementation,
            "chars": self.chars,
            "char_count": len(self.chars),
            "locked": self.locked,
            "base_name": self.base_name,
            "patch_name": self.patch_name,
            "category": self.category,
            "detail": self.detail,
            "replaced": self.result.replaced if self.result else None,
            "moved": self.result.moved if self.result else None,
            "free_positions": self.result.free_positions if self.result else None,
            "shared_positions": self.result.shared_positions if self.result else None,
        }


class JobManager:
    """FIFO 修补作业队列 + 单工作线程。"""

    def __init__(self, mode_store: ModeStore, max_recent: int = 100) -> None:
        self.mode_store = mode_store
        self._queue: "queue.Queue[PatchJob]" = queue.Queue()
        self._jobs: dict[str, PatchJob] = {}
        self._order: list[str] = []
        self._lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self._max_recent = max_recent
        self.on_success: Optional[Callable[[PatchJob], None]] = None

    def start(self) -> None:
        """启动工作线程（幂等）。"""
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._worker_loop, name="fontpatch-worker", daemon=True
            )
            self._worker.start()

    def submit(
        self,
        *,
        base_data: bytes,
        patch_data: bytes,
        chars: list[str],
        locked: set[int],
        base_name: str = "",
        patch_name: str = "",
    ) -> PatchJob:
        self.start()
        job = PatchJob(
            id=uuid.uuid4().hex[:12],
            created_at=time.time(),
            mode_at_submit=self.mode_store.get(),
            chars=list(chars),
            locked=sorted(locked),
            base_name=base_name,
            patch_name=patch_name,
            base_data=base_data,
            patch_data=patch_data,
        )
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            # 只保留最近 max_recent 个作业记录（已结束的旧作业）
            finished = [
                jid
                for jid in self._order
                if self._jobs[jid].status in ("succeeded", "failed")
            ]
            excess = len(self._order) - self._max_recent
            for jid in finished[: max(0, excess)]:
                self._jobs.pop(jid, None)
                self._order.remove(jid)
        self._queue.put(job)
        return job

    def get(self, job_id: str) -> Optional[PatchJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self, limit: int = 50) -> list[PatchJob]:
        with self._lock:
            ids = list(reversed(self._order[-limit:]))
            return [self._jobs[jid] for jid in ids if jid in self._jobs]

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.status in ("queued", "running"))

    # ------------------------------------------------------------------ worker
    def _worker_loop(self) -> None:
        while True:
            job = self._queue.get()
            try:
                self._process(job)
            except Exception as exc:  # 兜底：绝不让工作线程死掉
                job.status = "failed"
                job.category = "内部错误"
                job.detail = f"{type(exc).__name__}: {exc}"
                job.finished_at = time.time()
                job.done.set()
            finally:
                self._queue.task_done()

    def _process(self, job: PatchJob) -> None:
        job.status = "running"
        job.started_at = time.time()
        # 派发瞬间读取开关：在途作业绑定此实现直至结束；排队作业若在等待期间
        # 发生切换，则在这里读到新值，按回退后的实现交付。
        implementation = self.mode_store.get()
        job.implementation = implementation
        terminal_status = "failed"
        try:
            base = Psf2Font.parse(
                job.base_data, name=f"底库 {job.base_name or ''}".strip()
            )
            patch = Psf2Font.parse(
                job.patch_data, name=f"补字库 {job.patch_name or ''}".strip()
            )
            if implementation == IMPL_LEGACY:
                result = patch_font_legacy(base, patch, job.chars, set(job.locked))
            else:
                result = patch_font_fast(base, patch, job.chars, set(job.locked))
            job.result = result
            terminal_status = "succeeded"
        except (FontFormatError, PatchFailure) as exc:
            job.category = exc.category
            job.detail = exc.detail
            terminal_status = "failed"
        except Exception as exc:  # 解析/修补之外的意外
            job.category = "内部错误"
            job.detail = f"{type(exc).__name__}: {exc}"
            terminal_status = "failed"
        # 成功成品先发布（/download 立即可取），再写结束时间与终态；
        # 终态最后写入，保证轮询方一旦看到 succeeded/failed，duration_ms 已齐备。
        if terminal_status == "succeeded" and self.on_success is not None:
            try:
                self.on_success(job)
            except Exception:
                pass
        job.finished_at = time.time()
        job.status = terminal_status
        job.done.set()
        # 原始上传字节不再需要
        job.base_data = b""
        job.patch_data = b""
