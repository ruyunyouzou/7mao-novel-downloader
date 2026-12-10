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

from ..style import (
    TEXT_DIM, ACCENT, WARN,
    accent_color, modern_scrollbar_qss,
)
from ..widgets import nation_icon
from ..i18n import tr


# (图标, 名称 key, 状态 key, 状态色, 说明 key, 接入路径 key)
# 文案全部走 i18n：本页此前整页中文硬编码且没有 retranslate()，切语言后
# 仍是全中文（实测），是 i18n 覆盖最完整的一处缺口。
ITEMS: List[Tuple[str, str, str, str, str, str]] = [
    ("sumeru", "limit.comic_name", "limit.comic_status", WARN,
     "limit.comic_desc", "limit.comic_path"),
    ("fontaine", "limit.tts_name", "limit.tts_status", WARN,
     "limit.tts_desc", "limit.tts_path"),
    ("inazuma", "limit.mobile_name", "limit.mobile_status", ACCENT,
     "limit.mobile_desc", "limit.mobile_path"),
    ("natlan", "limit.mirror_name", "limit.mirror_status", TEXT_DIM,
     "limit.mirror_desc", "limit.mirror_path"),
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

        self.title = QLabel(tr("limit.title"))
        self.title.setObjectName("limitTitle")
        outer.addWidget(self.title)

        self.intro = QLabel(tr("limit.intro"))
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

        self._cards: List[Tuple[QFrame, dict]] = []
        for icon, name_key, status_key, status_color, desc_key, path_key in ITEMS:
            card, labels = self._make_card(
                icon, name_key, status_key, status_color, desc_key, path_key)
            cards.addWidget(card)
            self._cards.append((card, labels))

        cards.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        self.footer = QLabel(tr("limit.footer"))
        self.footer.setObjectName("limitFooter")
        outer.addWidget(self.footer)

    def _make_card(self, icon: str, name_key: str, status_key: str,
                   status_color: str, desc_key: str, path_key: str):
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

        name_lbl = QLabel(tr(name_key))
        name_lbl.setObjectName("limitCardName")
        head.addWidget(name_lbl)

        badge = QLabel(tr(status_key))
        badge.setObjectName("limitCardBadge")
        badge.setProperty("tone", status_color)
        badge.setToolTip(tr(status_key))
        head.addWidget(badge)
        head.addStretch()
        lay.addLayout(head)

        desc_lbl = QLabel(tr(desc_key))
        desc_lbl.setObjectName("limitCardDesc")
        desc_lbl.setWordWrap(True)
        desc_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        lay.addWidget(desc_lbl)

        path_lbl = QLabel(tr(path_key))
        path_lbl.setObjectName("limitCardPath")
        path_lbl.setWordWrap(True)
        lay.addWidget(path_lbl)
        labels = {"name_key": name_key, "status_key": status_key,
                  "name": name_lbl, "badge": badge,
                  "desc": desc_lbl, "path": path_lbl,
                  "desc_key": desc_key, "path_key": path_key}
        self._card_labels.append(name_lbl)
        self._card_labels += [badge, desc_lbl, path_lbl]
        return card, labels

    def retranslate(self) -> None:
        """语言切换后重译本页全部文案（此前缺失，切语言后整页仍是中文）。"""
        self.setWindowTitle(tr("common.feature_info"))
        self.title.setText(tr("limit.title"))
        self.intro.setText(tr("limit.intro"))
        self.footer.setText(tr("limit.footer"))
        for _card, lb in getattr(self, "_cards", []):
            lb["name"].setText(tr(lb["name_key"]))
            lb["badge"].setText(tr(lb["status_key"]))
            lb["badge"].setToolTip(tr(lb["status_key"]))
            lb["desc"].setText(tr(lb["desc_key"]))
            lb["path"].setText(tr(lb["path_key"]))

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
