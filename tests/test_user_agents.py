"""UA 指纹共享模块的回归测试。

背景：项目里 20 处 UA 字符串各写一遍样板，且 Chrome 版本**有意各不相同**
（文库8要 Edg/143 对齐参考 App，番茄/哔哩用多 UA 轮换池）。
收敛到 ``gui.user_agents`` 时最大的风险是「顺手统一版本」导致站点风控行为变化，
因此这里逐字锁定每个常量与历史字面量一致。
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from gui.user_agents import (  # noqa: E402
    ANDROID_CHROME_123,
    BILI_UA_POOL,
    DESKTOP_CHROME_120,
    DESKTOP_CHROME_121,
    DESKTOP_CHROME_124,
    DESKTOP_CHROME_UA,
    FANQIE_UA_POOL,
    IOS_SAFARI_17,
    MAC_CHROME_121,
    WENKU8_EDGE_UA,
    WENKU8_IMAGE_UA,
    WENKU8_IMAGE_UA_ALT,
    chrome_ua,
)

_WIN = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "


def test_wenku8_edge_fingerprint():
    """文库8必须带 Edg/143——Cloudflare 放行 WebView 时用的就是这一枚。"""
    assert WENKU8_EDGE_UA == _WIN + "Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0"
    assert WENKU8_IMAGE_UA == WENKU8_EDGE_UA


def test_wenku8_image_alt():
    assert WENKU8_IMAGE_UA_ALT == _WIN + "Chrome/142.0.0.0 Safari/537.36"


def test_desktop_variants():
    assert DESKTOP_CHROME_UA == _WIN + "Chrome/131.0.0.0 Safari/537.36"
    assert DESKTOP_CHROME_120 == _WIN + "Chrome/120.0.0.0 Safari/537.36"
    assert DESKTOP_CHROME_121 == _WIN + "Chrome/121.0.0.0 Safari/537.36"
    assert DESKTOP_CHROME_124 == _WIN + "Chrome/124.0.0.0 Safari/537.36"


def test_mac_android_ios():
    assert MAC_CHROME_121 == (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
    )
    # Android Chrome 必须带 Mobile 标记，缺了会被当成桌面 UA
    assert ANDROID_CHROME_123 == (
        "Mozilla/5.0 (Linux; Android 11; K) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/123.0.0.0 Mobile Safari/537.36"
    )
    assert IOS_SAFARI_17 == (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    )


def test_rotation_pools():
    """轮换池长度与内容必须保持原样（规避单一指纹被限流）。"""
    assert FANQIE_UA_POOL == (DESKTOP_CHROME_121, DESKTOP_CHROME_120, MAC_CHROME_121)
    assert BILI_UA_POOL == (ANDROID_CHROME_123, DESKTOP_CHROME_124, IOS_SAFARI_17)


def test_chrome_ua_builder():
    assert chrome_ua("120.0.0.0") == _WIN + "Chrome/120.0.0.0 Safari/537.36"
    assert chrome_ua("143.0.0.0", edge=True).endswith("Edg/143.0.0.0")
    # 未知平台回退到 Windows，不抛异常
    assert chrome_ua("120.0.0.0", platform="unknown") == _WIN + "Chrome/120.0.0.0 Safari/537.36"
