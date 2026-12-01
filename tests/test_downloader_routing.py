# -*- coding: utf-8 -*-
"""下载内核路由回归测试。

用户反馈：下载《Re:从零开始的异世界生活》（哔哩来源）时报
「接口错误: 书籍信息获取失败」。根因是七猫内核的 supports() 用了黑名单
（只排除 fanqie/wenku8），把后来新增的哔哩书也以更高 priority 抢走，
拿哔哩 id 去查七猫接口必然失败。修复为白名单后，本测试锁定：
每本书都必须落到自己来源的内核，且既有来源（七猫/番茄/文库8/阅读/未标注）
的选择完全不变——只修 bug，不改功能。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def pm():
    from gui.plugin.manager import PluginManager
    manager = PluginManager(os.path.join(ROOT, "src", "plugins"))
    manager.load_all()
    return manager


def _pick(pm, source):
    book = {"id": "12345", "title": "测试书", "source": source}
    d = pm.get_downloader(book)
    return str(getattr(d, "source_key", "") or "") if d else ""


@pytest.mark.parametrize("source,expected_key", [
    ("bilinovel", "bilinovel"),   # 哔哩书必须走哔哩内核（本次 bug 的核心）
    ("bili", "bilinovel"),
    ("linovelib", "bilinovel"),
    ("qimao", "qimao"),           # 以下验证既有功能不变
    ("", "qimao"),
    ("fanqie", "fanqie"),
    ("wenku8", "wenku8"),
    ("legado", "legado"),
])
def test_book_routes_to_own_kernel(pm, source, expected_key):
    assert _pick(pm, source) == expected_key


def test_qimao_supports_only_own_sources():
    """七猫 supports() 是白名单：只认七猫/未标注，不接管任何其他来源。"""
    from plugins.qimao_downloader_plugin import QimaoRealDownloader

    d = QimaoRealDownloader()
    assert d.supports({"source": "qimao"}) is True
    assert d.supports({"source": ""}) is True
    assert d.supports({}) is True
    for other in ("bilinovel", "bili", "linovelib", "fanqie", "wenku8",
                  "legado", "weread"):
        assert d.supports({"source": other}) is False, f"七猫不应接管 {other}"
