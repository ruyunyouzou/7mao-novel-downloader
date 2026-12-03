# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller 打包配置：GUI-novel下载器（七猫版）GUI
在 Windows 上执行： pyinstaller build.spec --clean --noconfirm

说明：
- PySide6 由 PyInstaller 内置 hook 自动收集（Qt 平台插件/样式/图像格式），
  无需手动 collect_all，体积更小且无冗余告警。
- 插件 .py 是 importlib 动态加载的，必须作为数据文件显式收集。
- 字体、图标同理，作为数据文件收集到 _MEIPASS，运行时由 resource_path 定位。
"""
from PyInstaller.utils.hooks import collect_data_files

# 项目资源：字体 / 插件源码 / 图标
datas = [
    ("assets", "assets"),
    # Qt 标准控件中文/俄文翻译（输入框右键菜单、消息框、文件对话框等）。
    # 显式随包分发到 assets/translations，不再依赖 PySide6 hook 是否收集
    # translations 目录（GitHub Actions 未锁版本时曾漏收，导致右键菜单退回英文）。
    ("assets/translations", "assets/translations"),
    # CLI 模式使用的字体与样式表位于 src/assets，需一并收集到 assets 根目录
    ("src/assets/HarmonyOS_Sans_SC_Regular.ttf", "assets"),
    ("src/assets/page_styles.css", "assets"),
    ("src/assets/stylesheet.css", "assets"),
    ("src/plugins", "src/plugins"),
    ("main.ico", "."),
    ("使用说明书.md", "."),
    # 更新源配置与 manifest 模板：随包分发，用户改 repo 即可换更新源，无需重打包
    ("update_config.json", "."),
    ("update-manifest.json", "."),
    # 文库8全站目录（mojimoon/wenku8, MIT）：全站别名搜索的地基
    ("src/gui/wenku8_core/data", "gui/wenku8_core/data"),
    # 哔哩内核混淆字体映射资源（bestnite 的 read.ttf / MI LANTING.ttf）
    ("src/gui/bili_core/fonts", "gui/bili_core/fonts"),
    # 阅读书源内置预设（经内核实测可用：轻小说百科 / 轻之文库）
    # 目标用 src/gui/resources，与 resource_path("src","gui","resources",...) 在
    # 打包模式拼出的 <exe>/src/gui/resources 一致；源码模式亦为项目根同路径。
    ("src/gui/resources", "src/gui/resources"),
]

# 三方库数据（ebooklib 的模板等）
datas += collect_data_files("ebooklib")

# 挑刺 #49：httpcloak 的原生库（lib/libhttpcloak-<os>-<arch>.so|dll|dylib）
# 不在 package_data 里，collect_data_files("httpcloak") 实测返回 0 项，
# 打包后会因找不到库导致 import 失败、静默回退裸 requests（全线 403）。
# 必须显式把整个 httpcloak/lib 目录收集到 _MEIPASS/httpcloak/lib，
# 与 client.py 的 Path(__file__).parent/"lib"/lib_name 搜索路径吻合。
import os as _os
try:
    import httpcloak as _httpcloak
    _hc_lib = _os.path.join(_os.path.dirname(_httpcloak.__file__), "lib")
    if _os.path.isdir(_hc_lib):
        datas.append((_hc_lib, "httpcloak/lib"))
except Exception:
    # 打包机未装 httpcloak 时不影响其它功能；但发布机必须装，否则指纹通道缺失
    pass
datas += collect_data_files("httpcloak")  # 保留：未来版本若声明 package_data 亦兼容

# 隐藏导入（动态加载或 hook 未覆盖的模块）
# 关键：gui / SLQimao 是 src 下的本地包，入口脚本靠运行时 sys.path.insert 加载，
# PyInstaller 静态分析看不到，必须显式声明，否则打包后闪退报 No module named 'gui'。
hiddenimports = [
    # 本地包（src 下，运行时动态加入 sys.path）——必须显式收集其全部子模块
    "gui", "SLQimao",
    "ebooklib", "ebooklib.epub", "ebooklib.plugins", "ebooklib.plugins.standard",
    "bs4", "lxml", "Crypto", "Crypto.Cipher", "Crypto.Util.Padding",
    "yaml", "requests", "httpcloak", "packaging", "rich", "colorama",
    # 听书与扫码登录（动态导入/隐式后端）
    "edge_tts", "qrcode", "qrcode.image.pil",
    "PIL", "PIL.Image", "PIL.ImageDraw", "PIL.ImageFont",
    # 番茄正文解密（woff2 字体解析）与搜索签名（a_bogus 依赖 SM3）
    "fontTools", "fontTools.ttLib", "brotli",
    "gmssl", "gmssl.sm3", "gmssl.func", "Cryptodome",
    "PySide6.QtMultimedia", "PySide6.QtTextToSpeech", "PySide6.QtNetwork",
    "PySide6.QtNetwork.QLocalServer", "PySide6.QtNetwork.QLocalSocket",  # 单实例保护
    # 官网登录：内嵌 Chromium（QWebEngineView + cookie 监听），PyInstaller hook 需收集
    "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore", "PySide6.QtWebEngine",
]

# 递归收集 gui / SLQimao / plugins 的所有子模块（views、plugin、gui/fanqie_core 内置番茄内核等），
# 避免只收顶层包、子模块仍缺失。
import sys as _sys
_sys.path.insert(0, "src")  # 让 collect_submodules 能定位到 src 下的本地包
from PyInstaller.utils.hooks import collect_submodules
hiddenimports += collect_submodules("gui")
hiddenimports += collect_submodules("SLQimao")
hiddenimports += collect_submodules("plugins")
hiddenimports = list(dict.fromkeys(hiddenimports))  # 去重并保序

a = Analysis(
    ["启动GUI.py"],
    # 必须把 src 加入 pathex：入口用 sys.path.insert(..., "src") 动态定位 gui/SLQimao，
    # 静态分析阶段看不到，需在这里补上，打包器才能解析到这两个包。
    pathex=[".", "src"],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas", "PyQt5", "PySide2"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GUI-novel下载器",
    icon="main.ico",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    # COLLECT 目录名保持旧名，与 GitHub Actions workflow 的 Compress-Archive 路径一致；
    # 用户实际运行的 exe 已更名为 GUI-novel下载器.exe（见上方 EXE name）。
    name="星隅小说下载器",
)
