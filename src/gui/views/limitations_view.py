# -*- coding: utf-8 -*-
"""受限功能占位说明页。

展示当前未接入的能力（如漫画/短剧、官方授权音色、移动端、镜像加速等），
并说明原因与可行的接入路径。这不是功能缺陷，而是数据源 / 授权 / 技术栈
差异导致的取舍。
"""

from __future__ import annotations

from typing import List, Tuple, Optional

from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QScrollArea, QFrame, QLabel, QSizePolicy,
)

from .. import nation_theme
from ..style import (
    BG_CARD, BORDER, TEXT, TEXT_DIM, ACCENT, WARN,
    accent_color, modern_scrollbar_qss,
)
from ..widgets import nation_icon
from ..i18n import tr


# (图标, 标题, 状态, 状态色, 说明, 接入路径)
ITEMS: List[Tuple[str, str, str, str, str, str]] = [
    (
        "sumeru", "漫画 / 短剧下载", "暂无稳定数据源", WARN,
        "七猫官方没有公开的漫画与短剧接口，现有开源协议也无法覆盖这类资源。"
        "因此没有可靠的下载链路，不做假的占位下载。",
        "接入路径：需先拿到稳定的章节/资源列表与文件接口，再复用本项目的任务队列与输出模块。",
    ),
    (
        "fontaine", "AI 音色 / 有声书", "官方授权音色不可得", WARN,
        "七猫的官方听书音色属于在线服务，需要账号体系与音频接口授权，无法直接复用。"
        "当前阅读器已提供 12 款基于 edge-tts 神经网络声线的二次元风格音色（风格演绎，非版权角色原声克隆），联网可用，离线回退系统 TTS。",
        "真正的角色原声克隆模型（如 GPT-SoVITS 角色音色）多为 CC-BY-NC 协议、体积数百 GB 且需显卡推理，无法合法打包进本软件；如需官方音色请走正规授权渠道。",
    ),
    (
        "inazuma", "移动端 Android / iOS", "技术栈不同", ACCENT,
        "本项目是 PySide6 桌面应用，无法直接运行在手机上。"
        "移动端需要独立的工程与构建流程。",
        "接入路径：可复用 gui/qimao_core.py 的协议层，用移动端框架另行开发界面。",
    ),
    (
        "natlan", "镜像加速", "小说下载暂无镜像", TEXT_DIM,
        "软件的镜像加速仅用于「检查更新 / 下载安装包」：内置 GitHub 官方与 ghfast / gh-proxy / ghproxy.net 三个国内镜像渠道。"
        "小说正文下载不涉及镜像加速——七猫走缓存 ZIP 链路（api-bc / api-ks 两个域名按接口分工），番茄走 fanqienovel.com 官方接口，均为单链路直连，目前稳定性足够。",
        "接入路径：若未来某条链路出现访问故障，再在对应内核网络层增加备用域名回退；当前无可用镜像域名，不宜盲目添加失败路径。",
    ),
]


class LimitationsView(QWidget):
    """受限功能说明页（占位，不做无效功能）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("limitationsPage")
        self.setWindowTitle(tr("common.feature_info"))
        self.store = getattr(parent, "store", None)
        if self.store is None:
            from ..datastore import DataStore
            self.store = DataStore()
        self._palette_data: Optional[dict] = None
        self._card_labels: List[QLabel] = []
        self._build_ui()
        self.apply_colors()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 18)
        outer.setSpacing(14)

        self.title = QLabel("尚未接入的功能")
        self.title.setObjectName("limitTitle")
        outer.addWidget(self.title)

        self.intro = QLabel(
            "以下功能来自番茄小说下载器，但在七猫版中暂未实现。"
            "这里说明原因与可行的接入路径 —— 不做无法真正工作的假功能。"
        )
        self.intro.setObjectName("limitIntro")
        self.intro.setWordWrap(True)
        outer.addWidget(self.intro)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        content = QWidget()
        cards = QVBoxLayout(content)
        cards.setContentsMargins(2, 4, 8, 4)
        cards.setSpacing(12)

        for icon, name, status, status_color, desc, path in ITEMS:
            cards.addWidget(self._make_card(icon, name, status, status_color, desc, path))

        cards.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        self.footer = QLabel("提示：这些能力也可以通过编写插件自行扩展，见「插件」页。")
        self.footer.setObjectName("limitFooter")
        outer.addWidget(self.footer)

    def _make_card(self, icon: str, name: str, status: str, status_color: str,
                   desc: str, path: str) -> QFrame:
        card = QFrame()
        card.setObjectName("limitCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)

        # 头部：图标 + 标题 + 状态徽章
        head = QHBoxLayout()
        ico = QLabel()
        ico.setObjectName("limitCardIcon")
        ico.setProperty("nation", icon)
        ico.setFixedSize(24, 24)
        head.addWidget(ico)

        name_lbl = QLabel(name)
        name_lbl.setObjectName("limitCardName")
        head.addWidget(name_lbl)

        badge = QLabel(status)
        badge.setObjectName("limitCardBadge")
        badge.setProperty("tone", status_color)
        badge.setToolTip(status)
        head.addWidget(badge)
        head.addStretch()
        lay.addLayout(head)

        desc_lbl = QLabel(desc)
        desc_lbl.setObjectName("limitCardDesc")
        desc_lbl.setWordWrap(True)
        desc_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        lay.addWidget(desc_lbl)

        path_lbl = QLabel(path)
        path_lbl.setObjectName("limitCardPath")
        path_lbl.setWordWrap(True)
        lay.addWidget(path_lbl)
        for lbl in (name_lbl, badge, desc_lbl, path_lbl):
            self._card_labels.append(lbl)
        return card

    # ------------------------------------------------------------------ 主题
    def apply_colors(self) -> None:
        """深浅主题与强调色同步：接入主窗口主题刷新链。

        本页此前把深色常量写死在内联 QSS 里，浅色主题下变成白底白字
        （帮助文档「15.7 浅色主题下某个页面显示异常」记录过该现象）。
        现在配色统一走这里，深/浅两套都清晰可读。
        """
        from .gui_rule_view import _palette as page_palette  # 与新版页面同一套配色

        # 主题权威状态在主窗口 _dark_theme（set_theme_mode 会即时更新），
        # 不能只读 store —— 截图/临时切换等场景 persist=False 时 store 仍是旧值，
        # 会导致页面配色与全局 QSS 不一致（浅色壳 + 深色页）。
        mw = self.window()
        if mw is not None and hasattr(mw, "_dark_theme"):
            dark = bool(mw._dark_theme)
        else:
            dark = str(self.store.settings_get("theme_mode", "dark") or "dark") != "light"
        accent = accent_color(str(self.store.settings_get("accent_color", "purple")
                                  or "purple"))
        p = page_palette(dark, accent)
        self._palette_data = p
        text, dim = p["text"], p["dim"]
        card_bg, line = p["card"], p["line"]

        self.setStyleSheet(
            f"QWidget#limitationsPage {{ background-color: {p['page']}; }}"
            + modern_scrollbar_qss(dark))

        self.title.setStyleSheet(
            f"QLabel#limitTitle {{ color: {text}; font-size: 22px; font-weight: bold; "
            "background: transparent; border: none; }")
        self.intro.setStyleSheet(
            f"QLabel#limitIntro {{ color: {dim}; font-size: 13px; "
            "background: transparent; border: none; }")
        self.footer.setStyleSheet(
            f"QLabel#limitFooter {{ color: {dim}; font-size: 12px; "
            "background: transparent; border: none; }")

        # 卡片本体 + 内部标签：全部用当前主题色，不再写死深色常量。
        qss = f"""
            QFrame#limitCard {{
                background-color: {card_bg};
                border: 1px solid {line};
                border-radius: 12px;
            }}
            QLabel#limitCardName {{ color: {text}; font-size: 15px; font-weight: bold;
                                    background: transparent; border: none; }}
            QLabel#limitCardDesc {{ color: {text}; font-size: 13px;
                                    background: transparent; border: none; }}
            QLabel#limitCardPath {{ color: {dim}; font-size: 12px;
                                    background: transparent; border: none; }}
        """
        for card in self.findChildren(QFrame, "limitCard"):
            card.setStyleSheet(qss)
        for lbl in self._card_labels:
            lbl.setStyleSheet(self._label_qss(lbl, text, dim))

        # 状态徽章：状态色在深/浅主题下都要够清晰；浅色主题适当加深。
        for badge in self.findChildren(QLabel, "limitCardBadge"):
            tone = str(badge.property("tone") or WARN)
            color = QColor(tone)
            if not color.isValid():
                color = QColor(WARN)
            if not dark:
                color = color.darker(140)
            badge.setStyleSheet(
                f"QLabel#limitCardBadge {{ color: {color.name()}; "
                f"border: 1px solid {color.name()}; border-radius: 10px; "
                "padding: 2px 10px; font-size: 12px; background: transparent; }")

        # 国徽图标随主题色重绘。
        for ico in self.findChildren(QLabel, "limitCardIcon"):
            nation = str(ico.property("nation") or "")
            if nation:
                ico.setPixmap(nation_icon(nation, accent, 24).pixmap(24, 24))

    @staticmethod
    def _label_qss(label: QLabel, text: str, dim: str) -> str:
        name = label.objectName()
        color = dim if name == "limitCardPath" else text
        size = 12 if name == "limitCardPath" else (15 if name == "limitCardName" else 13)
        weight = "bold; " if name == "limitCardName" else ""
        return (f"QLabel#{name} {{ color: {color}; font-size: {size}px; {weight}"
                "background: transparent; border: none; }")
