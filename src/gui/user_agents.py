"""浏览器 User-Agent 指纹常量（统一构造，避免字面量散落）。

背景：项目里 20 处 UA 字符串各写一遍「Mozilla/5.0 (Windows NT 10.0; Win64; x64)
AppleWebKit/537.36 (KHTML, like Gecko) Chrome/xxx」样板，样板部分重复、
Chrome 版本部分却**有意各不相同**：

- 文库8图片/鉴权链路用 ``Edg/143``（对齐参考 App 发行包，Cloudflare 放行 WebView）
- 番茄/哔哩用 120~124 的多 UA 轮换池（规避单一指纹被限流）
- 微信读书用 120（接口侧无强校验）

因此本模块**不强制统一版本**，只提供构造函数与常用指纹常量，
让「刻意不同」这件事显式可读，同时消掉样板重复。

设计契约：纯常量与纯函数，无外部依赖，核心层/插件均可安全导入。
"""

from __future__ import annotations

_WINDOWS = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
_MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
_ANDROID = "Mozilla/5.0 (Linux; Android 11; K) AppleWebKit/537.36"
_IOS = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15")


def chrome_ua(version: str, edge: bool = False, platform: str = "windows") -> str:
    """构造 Chromium 系 UA。

    :param version: Chrome 主版本，如 ``"143.0.0.0"``
    :param edge: 是否追加 ``Edg/<version>``（文库8链路需要）
    :param platform: ``windows`` / ``mac`` / ``android`` / ``ios``
    """
    base = {
        "windows": _WINDOWS,
        "mac": _MAC,
        "android": _ANDROID,
        "ios": _IOS,
    }.get(platform, _WINDOWS)
    if platform == "ios":
        # iOS Safari 不带 Chrome 标识，版本号语义不同
        return f"{base} (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ua = f"{base} (KHTML, like Gecko) Chrome/{version} Safari/537.36"
    if platform == "android":
        # Android Chrome 的 UA 带 Mobile 标记，与桌面版区分
        ua = f"{base} (KHTML, like Gecko) Chrome/{version} Mobile Safari/537.36"
    return f"{ua} Edg/{version}" if edge else ua


# ---- 常用指纹（按用途命名，调用方按语义取用） ----

# 文库8：与参考 App 发行包一致的桌面 Edge 指纹（Cloudflare 放行 WebView 时使用）
WENKU8_EDGE_UA = chrome_ua("143.0.0.0", edge=True)
# 文库8图片服务器主 UA / 轮换备用 UA
WENKU8_IMAGE_UA = WENKU8_EDGE_UA
WENKU8_IMAGE_UA_ALT = chrome_ua("142.0.0.0")
# 通用桌面 Chrome（封面/官方封面/搜索等）
DESKTOP_CHROME_UA = chrome_ua("131.0.0.0")
DESKTOP_CHROME_120 = chrome_ua("120.0.0.0")
DESKTOP_CHROME_121 = chrome_ua("121.0.0.0")
DESKTOP_CHROME_124 = chrome_ua("124.0.0.0")
MAC_CHROME_121 = chrome_ua("121.0.0.0", platform="mac")
ANDROID_CHROME_123 = chrome_ua("123.0.0.0", platform="android")
IOS_SAFARI_17 = chrome_ua("17.0", platform="ios")
# 哔哩主 UA（Android 10 + Chrome 124，source.py / search.py 共用）
BILI_ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

# 多 UA 轮换池（规避单一指纹被限流）
FANQIE_UA_POOL = (
    DESKTOP_CHROME_121,
    DESKTOP_CHROME_120,
    MAC_CHROME_121,
)
BILI_UA_POOL = (
    ANDROID_CHROME_123,
    DESKTOP_CHROME_124,
    IOS_SAFARI_17,
)
