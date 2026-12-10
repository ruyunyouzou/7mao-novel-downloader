"""更新对话框：展示新版本说明、下载渠道，支持强制更新拦截与一键升级。

由设置页「检查更新」与启动时静默检查共用。强制更新（manifest 的
min_version 高于本地）时隐藏「稍后再说」按钮，并拦截关闭。

一键升级：点主按钮后后台下载新版 zip → 解压 → 拉起独立 updater → 本程序退出，
由 updater 完成文件替换与重启。任一环节失败都会给出明确提示，并保留原来的
「下载渠道」按钮让用户手动下载兜底。
"""

from __future__ import annotations

import webbrowser
from typing import Any, Dict

from PySide6.QtCore import QUrl, Qt, QTimer
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTextBrowser,
    QProgressBar, QMessageBox, QFrame, QScrollArea, QWidget,
)


def request_restart_exit(win, schedule=None) -> None:
    """升级完成后可靠退出主程序，让 updater 接管覆盖并重启。

    背景：更新对话框由 ``dlg.exec()`` 启动，是嵌套事件循环。若在升级回调里
    直接 ``QApplication.quit()``，退出请求会被尚未收尾的模态循环吞掉——窗口
    关闭了、主循环却没退出，进程残留，updater 一直等不到 PID 消失，用户得
    再走一遍升级流程才碰巧重启（第一次没反应的根因）。

    修复：延迟一帧让模态循环完全退出、控制权回到主循环，再走主窗口
    ``close()`` 的完整清理路径（停 timer/worker，closeEvent 末尾自带 quit）。
    末尾再加一次延迟 quit 兜底，确保进程一定消失。

    :param win: 主窗口（需有 ``_force_quit`` 属性与 ``close()``），可为 None
    :param schedule: 延迟调度器 ``fn(callback)``，生产用 None（走 QTimer.singleShot(0)），
                     单测可注入同步调度器以便断言，避免 patch 全局 Qt 类导致事件循环挂起
    """
    from PySide6.QtWidgets import QApplication

    if schedule is None:
        def schedule(cb):
            QTimer.singleShot(0, cb)

    def _do_exit() -> None:
        app = QApplication.instance()
        try:
            if win is not None:
                win._force_quit = True   # 阻止托盘「隐藏」分支，强制真正退出
                win.close()              # 完整 closeEvent 清理 + 末尾延迟 quit
        except RuntimeError:  # noqa: BLE001 - 窗口已销毁
            pass
        if app is not None:
            # 兜底：close() 若未能退出主循环，再延迟一帧强制 quit
            QTimer.singleShot(0, app.quit)

    schedule(_do_exit)


class UpgradeDoneDialog(QDialog):
    """升级完成提示：替代系统原生 QMessageBox，沿用软件深色紫主题。

    仅做视觉呈现，行为与原 QMessageBox.information 一致（单一「确定」关闭）。
    """

    def __init__(self, old_ver: str, new_ver: str, message: str, parent=None) -> None:
        super().__init__(parent)
        from .i18n import tr
        self.setWindowTitle(tr("update.title"))
        self.setObjectName("upgradeDoneDialog")
        self.setModal(True)
        self.setFixedWidth(430)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        top = QFrame()
        top.setObjectName("udTop")
        top.setFixedHeight(5)
        root.addWidget(top)

        body = QVBoxLayout()
        body.setContentsMargins(26, 22, 26, 20)
        body.setSpacing(10)
        ic = QLabel("✓")
        ic.setObjectName("udIcon")
        ic.setAlignment(Qt.AlignCenter)
        body.addWidget(ic)

        title = QLabel("升级包已就绪")
        title.setObjectName("udTitle")
        title.setAlignment(Qt.AlignCenter)
        body.addWidget(title)

        vrow = QHBoxLayout()
        vrow.setSpacing(9)
        vrow.addStretch()
        o = QLabel(str(old_ver))
        o.setObjectName("udVerOld")
        vrow.addWidget(o)
        a = QLabel("→")
        a.setObjectName("udVerArrow")
        vrow.addWidget(a)
        n = QLabel("v" + str(new_ver).lstrip("v"))
        n.setObjectName("udVerNew")
        vrow.addWidget(n)
        vrow.addStretch()
        body.addLayout(vrow)

        msg = QLabel(message)
        msg.setObjectName("udMsg")
        msg.setWordWrap(True)
        msg.setAlignment(Qt.AlignCenter)
        body.addWidget(msg)

        btn = QPushButton("确定，开始更新")
        btn.setObjectName("udBtn")
        btn.setDefault(True)
        btn.clicked.connect(self.accept)
        brow = QHBoxLayout()
        brow.addStretch()
        brow.addWidget(btn)
        brow.addStretch()
        body.addLayout(brow)
        root.addLayout(body)

        self.setStyleSheet("""
            QDialog#upgradeDoneDialog { background: #20212a; }
            QFrame#udTop {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #B39DDB, stop:.6 #7E6AA6, stop:1 #4fc3d9);
            }
            QLabel#udIcon {
                color: #d9c9f5; background: rgba(179,157,219,.16);
                border: 1px solid rgba(179,157,219,.4); border-radius: 15px;
                font-size: 24px; font-weight: 700;
            }
            QLabel#udIcon { min-width: 50px; max-width: 50px; min-height: 50px; max-height: 50px; }
            QLabel#udTitle { color: #f2eefb; font-size: 18px; font-weight: 700; }
            QLabel#udVerOld {
                color: #9a9aa6; background: #2c2c35; border-radius: 20px;
                padding: 3px 11px; font-size: 11px;
            }
            QLabel#udVerArrow { color: #B39DDB; font-size: 14px; font-weight: 700; }
            QLabel#udVerNew {
                color: #fff; font-weight: 700; font-size: 11px; padding: 3px 12px;
                border-radius: 20px;
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #B39DDB, stop:1 #7E6AA6);
            }
            QLabel#udMsg { color: #b9b9c4; font-size: 12.5px; line-height: 150%; }
            QPushButton#udBtn {
                color: #fff; font-weight: 600; font-size: 13px; padding: 9px 22px;
                border: none; border-radius: 8px;
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #B39DDB, stop:1 #7E6AA6);
            }
            QPushButton#udBtn:hover {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #C6B3E8, stop:1 #8E78BC);
            }
        """)


class UpdateDialog(QDialog):
    """更新提示对话框。

    参数 result 为 update_core.check_update() 返回的字典。
    """

    def __init__(self, result: Dict[str, Any], parent=None) -> None:
        super().__init__(parent)
        from .i18n import tr
        self._tr = tr
        self.result = result
        force = bool(result.get("force"))
        self._worker = None  # UpgradeWorker 实例

        self.setWindowTitle(tr("update.title"))
        self.setObjectName("updateDialog")  # 局部美化样式锚点
        self.setModal(True)
        self.setMinimumWidth(560)
        self.setMinimumHeight(420)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(12)

        # 标题行
        title = QLabel(tr("update.new_version"))
        title.setObjectName("upTitle")
        root.addWidget(title)

        # 版本流徽章：当前 → 最新
        ver_row = QHBoxLayout()
        ver_row.setSpacing(8)
        cur = QLabel(str(result.get("current", "")))
        cur.setObjectName("upVerOld")
        arrow = QLabel("→")
        arrow.setObjectName("upVerArrow")
        latest = QLabel("v" + str(result.get("latest", "")).lstrip("v"))
        latest.setObjectName("upVerNew")
        ver_row.addWidget(cur)
        ver_row.addWidget(arrow)
        ver_row.addWidget(latest)
        ver_row.addStretch()
        root.addLayout(ver_row)

        if force:
            warn = QLabel(tr("update.force_hint"))
            warn.setStyleSheet("color: #f44336; font-weight: 600;")
            warn.setWordWrap(True)
            root.addWidget(warn)

        # 更新说明：按版本分组渲染成卡片（纯展示，内容来自 manifest.notes）
        self._build_notes_cards(root, result.get("notes") or "",
                                str(result.get("latest", "")))

        # ---- 一键升级区 ----
        self.upgrade_bar = QVBoxLayout()
        from .widgets import nation_icon
        from PySide6.QtCore import QSize
        self.btn_upgrade = QPushButton(tr("update.upgrade_now"))
        self.btn_upgrade.setObjectName("upgradeBtn")
        self.btn_upgrade.setIcon(nation_icon("natlan", "#EC4923", 18))
        self.btn_upgrade.setIconSize(QSize(18, 18))
        self.btn_upgrade.setMinimumHeight(40)
        self.btn_upgrade.clicked.connect(self._start_upgrade)
        self.upgrade_bar.addWidget(self.btn_upgrade)

        self.upgrade_status = QLabel("")
        self.upgrade_status.setWordWrap(True)
        self.upgrade_status.setStyleSheet("font-size: 11px; color: #888;")
        self.upgrade_status.hide()
        self.upgrade_bar.addWidget(self.upgrade_status)

        self.upgrade_progress = QProgressBar()
        self.upgrade_progress.setRange(0, 100)
        self.upgrade_progress.hide()
        self.upgrade_bar.addWidget(self.upgrade_progress)
        root.addLayout(self.upgrade_bar)

        # 下载渠道按钮（手动兜底）
        channels = result.get("channels") or []
        if channels:
            ch_label = QLabel(tr("update.channels"))
            ch_label.setObjectName("upChLabel")
            root.addWidget(ch_label)
        for ch in channels:
            name = ch.get("name") or tr("update.download")
            url = ch.get("url") or ""
            # 保留 QPushButton 与 _open 行为，仅做卡片化视觉（左侧图标 + 名称）
            btn = QPushButton(f"  ⬇  {name}")
            btn.setObjectName("channelBtn")
            btn.setToolTip("官方源，最可靠" if "github" in name.lower() else "国内镜像加速")
            btn.clicked.connect(lambda _checked=False, u=url: self._open(u))
            root.addWidget(btn)

        # 底部按钮
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        if not force:
            later = QPushButton(tr("update.later"))
            later.clicked.connect(self.reject)
            btn_row.addWidget(later)
            close_btn = QPushButton(tr("update.close"))
            close_btn.clicked.connect(self.accept)
            btn_row.addWidget(close_btn)
        else:
            # 强制更新：只给一个「前往下载」按钮，点渠道按钮不算关闭
            go_btn = QPushButton(tr("update.goto_download"))
            go_btn.clicked.connect(self._on_force_go)
            btn_row.addWidget(go_btn)
        root.addLayout(btn_row)

        self.setStyleSheet("""
            QDialog#updateDialog { background: #1c1d24; }
            QDialog#updateDialog QLabel { color: #b9b9c4; font-size: 12.5px; }
            QLabel#upTitle { color: #f2eefb; font-size: 18px; font-weight: 700; }
            QLabel#upVerOld {
                color: #9a9aa6; background: #2c2c35; border-radius: 20px;
                padding: 3px 11px; font-size: 11px;
            }
            QLabel#upVerArrow { color: #B39DDB; font-size: 14px; font-weight: 700; }
            QLabel#upVerNew {
                color: #fff; font-weight: 700; font-size: 11px; padding: 3px 12px;
                border-radius: 20px;
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #B39DDB, stop:1 #7E6AA6);
            }
            QLabel#upChLabel { color: #8d8d99; font-size: 12px; }

            /* 版本卡片 */
            QFrame#upNoteCard {
                background: #21222a; border: 1px solid #32323b;
                border-radius: 9px;
            }
            QFrame#upNoteCardNew {
                background: #252330; border: 1px solid #4a3f63;
                border-radius: 9px;
            }
            QLabel#upNoteVer {
                color: #dcd3f0; font-weight: 700; font-size: 11.5px;
            }
            QLabel#upNoteVerNew {
                color: #fff; font-weight: 700; font-size: 11px; padding: 2px 10px;
                border-radius: 20px;
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #B39DDB, stop:1 #7E6AA6);
            }
            QLabel#upNoteDate { color: #7d7d88; font-size: 10.5px; }
            QLabel#upNoteLine { color: #b9b9c4; font-size: 11.5px; }
            QLabel#upNoteTick { color: #81c784; font-size: 11.5px; font-weight: 700; }

            /* 渠道按钮：卡片式 */
            QPushButton#channelBtn {
                padding: 10px 13px; border-radius: 8px; text-align: left;
                background: #21222a; border: 1px solid #32323b; color: #dcd3f0;
            }
            QPushButton#channelBtn:hover {
                background: #2a2836; border-color: #B39DDB;
            }
            /* 一键升级：淡紫渐变 */
            QPushButton#upgradeBtn {
                padding: 10px 12px; border-radius: 9px; font-weight: 600;
                color: #fff; border: none;
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #B39DDB, stop:1 #7E6AA6);
            }
            QPushButton#upgradeBtn:hover {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #C6B3E8, stop:1 #8E78BC);
            }
            QPushButton#upgradeBtn:disabled { background: #55545e; color: #b9b9c4; }
            QTextBrowser {
                background: transparent; border: 1px solid rgba(128,128,128,0.25);
                border-radius: 8px; padding: 8px;
            }
        """)

    def _build_notes_cards(self, parent_layout: QVBoxLayout, notes: str,
                           latest: str) -> None:
        """把 manifest 的更新说明按版本分组渲染成卡片（纯展示，内容不变）。

        解析失败或没有版本行时，回退为原来的纯文本 QTextBrowser，保证零回归。
        """
        cleaned = self._clean_notes(notes or "")
        # 识别形如 "5.0.27 ..." / "v5.0.27 ..." 的版本行
        import re
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
        groups: list = []
        for ln in lines:
            m = re.match(r"^v?(\d+\.\d+[\d.]*)\s*(.*)$", ln)
            if m:
                groups.append([m.group(1), [m.group(2)] if m.group(2).strip() else []])
            elif groups:
                groups[-1][1].append(ln)
            else:
                groups.append(["", [ln]])

        if not groups:
            notes_browser = QTextBrowser()
            notes_browser.setOpenExternalLinks(True)
            notes_browser.setPlainText(cleaned)
            notes_browser.setMinimumHeight(120)
            parent_layout.addWidget(notes_browser)
            return

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setMinimumHeight(130)
        scroll.setMaximumHeight(240)
        holder = QWidget()
        hv = QVBoxLayout(holder)
        hv.setContentsMargins(2, 2, 6, 2)
        hv.setSpacing(8)
        latest_num = str(latest or "").lstrip("v")
        for ver, items in groups[:12]:
            is_new = bool(ver) and ver == latest_num
            card = QFrame()
            card.setObjectName("upNoteCardNew" if is_new else "upNoteCard")
            cv = QVBoxLayout(card)
            cv.setContentsMargins(12, 10, 12, 10)
            cv.setSpacing(5)
            top = QHBoxLayout()
            if ver:
                vb = QLabel("v" + ver + (" 最新" if is_new else ""))
                vb.setObjectName("upNoteVerNew" if is_new else "upNoteVer")
                top.addWidget(vb)
            top.addStretch()
            cv.addLayout(top)
            for it in items:
                row = QHBoxLayout()
                row.setSpacing(7)
                tick = QLabel("✓")
                tick.setObjectName("upNoteTick")
                row.addWidget(tick)
                body = QLabel(it)
                body.setObjectName("upNoteLine")
                body.setWordWrap(True)
                row.addWidget(body, 1)
                cv.addLayout(row)
            hv.addWidget(card)
        scroll.setWidget(holder)
        parent_layout.addWidget(scroll)

    # ---------------------------------------------------------------- 一键升级
    def _start_upgrade(self) -> None:
        """点击一键升级：启动后台下载并安装。"""
        from .update_installer import UpgradeWorker
        self.btn_upgrade.setEnabled(False)
        self.btn_upgrade.setText(self._tr("update.upgrading"))
        self.upgrade_status.show()
        self.upgrade_progress.show()
        self.upgrade_progress.setValue(0)
        self.upgrade_status.setText(self._tr("update.upgrade_preparing"))

        self._worker = UpgradeWorker(version=str(self.result.get("latest") or ""), parent=self)
        self._worker.progress.connect(self.upgrade_progress.setValue)
        self._worker.status.connect(self.upgrade_status.setText)
        self._worker.done.connect(self._on_upgrade_done)
        self._worker.start()

    def _on_upgrade_done(self, r: Dict[str, Any]) -> None:
        self._worker = None
        if r.get("ok") and r.get("need_restart"):
            # 更新进程已拉起，本程序即将退出；隐藏对话框，让主窗口走退出流程
            self.upgrade_status.setText(self._tr("update.upgrade_restarting"))
            self.upgrade_progress.setValue(100)
            # 主题化完成弹窗（替代系统原生 QMessageBox，行为一致：单一确定关闭）
            UpgradeDoneDialog(
                str(self.result.get("current", "")),
                str(self.result.get("latest", "")),
                self._tr("update.upgrade_restart_hint"),
                self,
            ).exec()
            self.accept()  # 先关更新对话框
            # 可靠退出：延迟一帧 + 走主窗口 close()（详见 request_restart_exit 注释）
            request_restart_exit(self._find_main_window())
            return

        # 失败：恢复按钮，给出提示，引导手动下载
        self.btn_upgrade.setEnabled(True)
        self.btn_upgrade.setText(self._tr("update.upgrade_now"))
        self.upgrade_progress.hide()
        err = r.get("error") or self._tr("update.upgrade_failed")
        self.upgrade_status.setText(err)
        QMessageBox.warning(
            self, self._tr("update.upgrade_failed"),
            f"{err}\n\n{self._tr('update.upgrade_fallback')}",
        )

    def _find_main_window(self):
        """沿 parent 链找主窗口（带 _force_quit 属性的那个）。"""
        w = self.parent()
        while w is not None:
            if hasattr(w, "_force_quit"):
                return w
            w = w.parent() if hasattr(w, "parent") else None
        # 兜底：遍历顶层窗口
        from PySide6.QtWidgets import QApplication
        try:
            import shiboken6
            valid = shiboken6.isValid
        except Exception:  # noqa: BLE001
            valid = lambda _o: True  # noqa: E731
        for top in QApplication.topLevelWidgets():
            if not valid(top):
                continue
            if hasattr(top, "_force_quit"):
                return top
        return None

    # ---------------------------------------------------------------- 静态工具
    @staticmethod
    def _clean_notes(text: str) -> str:
        """去掉常见 Markdown 标记，纯文本展示。"""
        import re
        s = str(text or "")
        s = re.sub(r"```.*?```", "", s, flags=re.S)      # 代码块（含 olib 风格注释块）
        s = re.sub(r"<!--.*?-->", "", s, flags=re.S)      # HTML 注释
        s = re.sub(r"^#{1,6}\s*", "", s, flags=re.M)      # 标题
        s = re.sub(r"^\s*[-*]\s+", "", s, flags=re.M)     # 列表
        s = re.sub(r"\*\*(.*?)\*\*", r"\1", s)            # 粗体
        s = re.sub(r"\*(.*?)\*", r"\1", s)                # 斜体
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)   # 链接
        return s.strip()

    @staticmethod
    def _open(url: str) -> None:
        if not url:
            return
        try:
            QDesktopServices.openUrl(QUrl(url))
        except Exception:  # noqa: BLE001
            webbrowser.open(url)

    def _on_force_go(self) -> None:
        """强制更新点「前往下载」：打开首选渠道后允许关闭。"""
        channels = self.result.get("channels") or []
        if channels:
            self._open(channels[0].get("url") or "")
        self._force_accepted = True
        super().accept()

    def closeEvent(self, event) -> None:  # noqa: N802
        """强制更新时拦截右上角 X / Esc，只能通过「前往下载」离开。"""
        if self.result.get("force") and not getattr(self, "_force_accepted", False):
            event.ignore()
            return
        super().closeEvent(event)

    def reject(self) -> None:
        if self.result.get("force") and not getattr(self, "_force_accepted", False):
            return
        super().reject()

    _force_accepted = False


def show_update_dialog(result: Dict[str, Any], parent=None) -> None:
    """便捷入口：弹出更新对话框。"""
    dlg = UpdateDialog(result, parent)
    dlg.exec()
