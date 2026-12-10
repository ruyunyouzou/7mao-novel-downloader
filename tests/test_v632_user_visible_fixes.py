"""v6.0.32 回归：下载暂停响应、文件名模板清洗、保存目录不丢配置。

这三个问题都属于「功能写了但没达到目的」，且都不会抛异常，只能靠
行为断言锁死：
  1. ProgressThrottle 把重复百分比节流掉，导致章节循环里的暂停检测
     根本没机会执行；
  2. render_filename 遇到空占位符留下 `书名_.txt` / `书名_{vol}.txt`；
  3. 保存目录在启动时做 isdir 校验，目录暂不可用就把用户配置换成默认值。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from gui import qimao_core as C  # noqa: E402
from gui import main_window as MW  # noqa: E402


# ---------------------------------------------------------------- 暂停响应

def test_throttle_drops_repeated_percent():
    """普通进度仍然节流：同值重复不发（否则 UI 每秒刷新上千次）。"""
    seen: list[int] = []
    t = C.ProgressThrottle(seen.append, step=1)
    for _ in range(5):
        t(50)
    assert seen == [50]


def test_throttle_tick_always_forwards():
    """tick 必须每次都转发，否则暂停检测被节流挡掉。"""
    seen: list[int] = []
    t = C.ProgressThrottle(seen.append, step=1)
    for _ in range(5):
        t.tick(50)
    assert seen == [50] * 5


def test_pause_detected_on_first_tick_after_pause():
    """模拟：进度停在 73%，用户点暂停 → 下一次 tick 就必须抛出取消。"""
    from gui.plugin.base import DownloadCancelled

    state = {"paused": False, "checks": 0}

    def cb(_v):
        state["checks"] += 1
        if state["paused"]:
            raise DownloadCancelled()

    t = C.ProgressThrottle(cb, step=1)
    t.tick(73)
    state["paused"] = True
    state["checks"] = 0
    with pytest.raises(DownloadCancelled):
        t.tick(73)
    assert state["checks"] == 1


def test_pause_not_detected_with_plain_throttle():
    """对照：走普通 __call__ 时同值重复被节流，暂停检测不到（旧行为）。"""
    state = {"paused": False, "checks": 0}

    def cb(_v):
        state["checks"] += 1

    t = C.ProgressThrottle(cb, step=1)
    t(73)
    state["paused"] = True
    state["checks"] = 0
    t(73)
    t(73)
    assert state["checks"] == 0


def test_build_txt_uses_tick_in_chapter_loop():
    """章节循环必须用 tick，用回 report(...) 就等于暂停失效。"""
    import inspect
    src = inspect.getsource(C.build_txt)
    assert "report.tick(" in src
    # 渲染阶段封顶 99 的调用点不允许再用普通 report(
    for line in src.splitlines():
        if "min(99, 40 + int((i + 1)" in line:
            assert "report.tick(" in line, line


# ------------------------------------------------------------ 文件名模板

@pytest.mark.parametrize("tpl,expected", [
    ("{title}_{author}", "书名"),            # 无作者 → 不留尾部下划线
    ("{title}_{vol}", "书名"),               # 未知占位符 → 不留花括号
    ("  {title}_  ", "书名"),                # 首尾分隔符
    ("__{title}__", "书名"),
    ("{title} - {author}", "书名"),
])
def test_render_filename_collapses_empty_placeholders(tpl, expected):
    assert C.render_filename(tpl, "书名", fmt="txt") == expected


def test_render_filename_keeps_author_when_present():
    assert C.render_filename("{title}_{author}", "书名", author="作者") == "书名_作者"


def test_render_filename_keeps_chapter_range():
    """章节范围是分卷导出的防覆盖关键，不能被折叠逻辑破坏。"""
    assert C.render_filename(
        "{title}_{start}-{end}", "书名", start=1, end=30) == "书名_1-30"
    assert C.render_filename(
        "{title}_{vol}_{start}-{end}", "书名", start=1, end=10) == "书名_1-10"


def test_clean_name_template_normalizes_settings_input():
    assert C.clean_name_template("{title}_") == "{title}"
    assert C.clean_name_template("_ {title}") == "{title}"
    assert C.clean_name_template("   ") == "{title}"
    assert C.clean_name_template("{title}_{author}") == "{title}_{author}"


def test_volume_filename_template_reuses_clean():
    from gui.wenku8_core.wenku8_volumes import volume_filename_template as vft
    # 用户模板带尾部分隔符时不应拼出双下划线
    assert vft("{title}_", "第一卷") == "{title}_第一卷_{start}-{end}"
    assert vft("", "第一卷") == "{title}_第一卷_{start}-{end}"


# ------------------------------------------------------------ 保存目录

def _fake_win(store):
    """构造只带 store 的最小对象，避免真的建 MainWindow（会拉整个 UI）。"""
    obj = MW.MainWindow.__new__(MW.MainWindow)
    obj.store = store
    return obj


def test_resolve_dir_setting_keeps_unreachable_path(tmp_path):
    """目录暂时不可用（U 盘没插）时，配置值必须原样保留。"""
    missing = str(tmp_path / "not_mounted" / "novels")

    class FakeStore:
        def settings_get(self, key, default=None):
            return missing if key == "default_save_dir" else default

    win = _fake_win(FakeStore())
    got = win._resolve_dir_setting("default_save_dir", "七猫小说")
    assert got == missing
    assert not os.path.isdir(got)  # 确认这条路径确实不存在


def test_resolve_dir_setting_falls_back_when_never_configured():
    class FakeStore:
        def settings_get(self, key, default=None):
            return ""

    win = _fake_win(FakeStore())
    got = win._resolve_dir_setting("fanqie_save_dir", "番茄小说")
    assert got.endswith("番茄小说")
    assert os.path.isabs(got)
