"""Playwright 浏览器兜底（移植自 bestnite/bilinovel-downloader）。

当算法路径无法解析 chapterlog.js、或页面用 CSS 把诱饵段落设为隐藏时，
启用真实浏览器：把章节 HTML 落地为临时文件，让浏览器执行 chapterlog.js
完成段内重排，再用 getComputedStyle 删除 display:none / 归零 transform 的
隐藏元素，取回处理后的 DOM。

设计要点（来自 bestnite）：
- 浏览器实例与 page 复用，避免每章启动浏览器；
- 把 window.location.replace 替换成 console.log，防止从 file:// 跳转到线上；
- 相对资源路径补全为绝对 URL；
- 等待 chapterlog.js 网络请求与 #acontent 可见。

依赖 playwright 为可选：未安装或启动失败时，调用方应回退到纯算法路径。
"""

from __future__ import annotations

import os
import tempfile
import threading
from typing import Optional

from ..logutil import log_error

_SITE = "https://www.bilinovel.com"

_REMOVE_HIDDEN_JS = r"""
(function() {
  const acontent = document.getElementById('acontent');
  if (!acontent) return 0;
  let removed = 0;
  const els = acontent.querySelectorAll('*');
  for (let i = els.length - 1; i >= 0; i--) {
    const el = els[i];
    const cs = window.getComputedStyle(el);
    if (cs.display === 'none' ||
        cs.transform === 'matrix(0, 0, 0, 0, 0, 0)' ||
        cs.visibility === 'hidden') {
      el.remove();
      removed++;
    }
  }
  return removed;
})()
"""


class BrowserFallback:
    """复用的 Playwright 浏览器兜底处理器（懒加载、线程安全）。"""

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._lock = threading.Lock()
        self._failed = False  # 启动失败后不再重试
        # 熔断：浏览器启动了但连续取不到有效 DOM 时，本次会话内不再尝试，
        # 避免每个异常章节都白等两次超时（实测单次 process 可达 20 秒）。
        self._consecutive_failures = 0
        self._disabled = False

    @staticmethod
    def available() -> bool:
        try:
            import importlib.util
            return importlib.util.find_spec("playwright") is not None
        except Exception:  # noqa: BLE001
            return False

    def _ensure(self) -> bool:
        if self._failed:
            return False
        if self._page is not None:
            return True
        with self._lock:
            if self._page is not None:
                return True
            try:
                from playwright.sync_api import sync_playwright
                self._pw = sync_playwright().start()
                self._browser = self._pw.chromium.launch(headless=self.headless)
                self._context = self._browser.new_context()
                self._page = self._context.new_page()
                return True
            except Exception:  # noqa: BLE001
                self._failed = True
                self.close()
                return False

    #: 连续多少次拿不到有效 DOM 后熔断（一次 process 内部已有 2 段超时）
    _FAIL_THRESHOLD = 2

    def process(self, html: str, timeout_ms: int = 10000) -> Optional[str]:
        """执行脚本并清理隐藏元素，返回处理后的完整 HTML；失败返回 None。

        连续失败达到阈值后熔断：本会话内直接返回 None，不再白等超时。
        """
        if self._disabled:
            return None
        result = self._process_once(html, timeout_ms=timeout_ms)
        if result is None:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._FAIL_THRESHOLD:
                self._disabled = True
        else:
            self._consecutive_failures = 0
        return result

    def _process_once(self, html: str, timeout_ms: int = 10000) -> Optional[str]:
        """单次浏览器处理（不含熔断统计）。"""
        if not self._ensure():
            return None
        prepared = html.replace("window.location.replace", "console.log")
        prepared = prepared.replace('src="/', f'src="{_SITE}/')
        prepared = prepared.replace('href="/', f'href="{_SITE}/')
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(suffix=".html", prefix="bili-chapter-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(prepared)
            with self._lock:
                try:
                    self._page.goto("file://" + tmp_path.replace(os.sep, "/"),
                                    wait_until="load", timeout=timeout_ms)
                except Exception:  # noqa: BLE001
                    pass  # 跳转到线上被拦造成的 load 异常可忽略
                try:
                    self._page.wait_for_selector("#acontent", timeout=timeout_ms)
                except Exception:  # noqa: BLE001
                    return None
                try:
                    self._page.evaluate(_REMOVE_HIDDEN_JS)
                except Exception:  # noqa: BLE001
                    pass
                return self._page.content()
        except Exception:  # noqa: BLE001
            return None
        finally:
            if tmp_path and os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def close(self) -> None:
        # 关闭失败不阻断退出，但必须留痕：静默吞掉会导致「退出后残留
        # chromium 进程」这类问题只能靠猜（用户侧看不到任何信息）。
        try:
            if self._browser:
                self._browser.close()
        except Exception as exc:  # noqa: BLE001
            log_error("哔哩浏览器关闭失败（可能残留后台进程）", exc,
                      tag="bili.browser")
        try:
            if self._pw:
                self._pw.stop()
        except Exception as exc:  # noqa: BLE001
            log_error("Playwright 运行时停止失败", exc, tag="bili.browser")
        self._browser = self._context = self._page = self._pw = None
