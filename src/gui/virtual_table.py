"""虚拟化表格模型：按需返回单元格数据，绝不预创建 N×C 个 item 对象。

背景（实测，PySide6 6.12.0 + Python 3.11.1）：
    QTableWidget.setItem 累计创建约 300 个 QTableWidgetItem 后，进程直接
    Fatal error: none_dealloc（C 扩展引用计数错误），连退出都走不完。
    换成 QTableView + QStandardItemModel 一样会崩（因为它同样预创建 item）。
    只有 QAbstractTableModel 在 data() 里按需返回、由视图只渲染可见区域，
    5 万行仍稳定运行。

附带收益：主线程不再一次性创建几千个对象，切页/筛选不阻塞，消除「未响应」。
"""
from __future__ import annotations

from typing import Any, Callable, List, Optional, Sequence

from PySide6.QtCore import Qt, QAbstractTableModel, QModelIndex


class VirtualTableModel(QAbstractTableModel):
    """按需取数的表格模型。

    ``getters`` 每个元素是一个 ``(row_obj, row_index) -> value`` 的可调用对象，
    只在 Qt 真正绘制某个单元格时才被调用。
    """

    def __init__(
        self,
        headers: Sequence[str],
        getters: Sequence[Callable[[Any, int], Any]],
        parent=None,
        user_role: Optional[Callable[[Any, int], Any]] = None,
        checkable_col: Optional[int] = None,
        is_checked: Optional[Callable[[Any], bool]] = None,
        set_checked: Optional[Callable[[Any, bool], None]] = None,
    ) -> None:
        super().__init__(parent)
        self._headers: List[str] = list(headers)
        self._getters: List[Callable[[Any, int], Any]] = list(getters)
        self._user_role = user_role
        self._checkable_col = checkable_col
        self._is_checked = is_checked
        self._set_checked = set_checked
        self._rows: List[Any] = []

    # ---- QAbstractTableModel 契约 ----
    def rowCount(self, parent=QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._getters)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        r, c = index.row(), index.column()
        obj = self._rows[r]
        if role == Qt.DisplayRole:
            if 0 <= c < len(self._getters):
                value = self._getters[c](obj, r)
                return "" if value is None else str(value)
        elif role == Qt.UserRole and self._user_role is not None:
            return self._user_role(obj, r)
        elif (role == Qt.CheckStateRole and c == self._checkable_col
              and self._is_checked is not None):
            return Qt.Checked if self._is_checked(obj) else Qt.Unchecked
        return None

    def setData(self, index: QModelIndex, value: Any,
                role: int = Qt.EditRole) -> bool:
        if (role == Qt.CheckStateRole and index.column() == self._checkable_col
                and self._set_checked is not None
                and 0 <= index.row() < len(self._rows)):
            self._set_checked(self._rows[index.row()], value == Qt.Checked)
            self.dataChanged.emit(index, index, [Qt.CheckStateRole])
            return True
        return False

    def flags(self, index: QModelIndex) -> Qt.ItemFlags:
        flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if index.column() == self._checkable_col:
            flags |= Qt.ItemIsUserCheckable
        return flags

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role: int = Qt.DisplayRole) -> Any:
        if (role == Qt.DisplayRole and orientation == Qt.Horizontal
                and 0 <= section < len(self._headers)):
            return self._headers[section]
        return None

    # ---- 便捷方法 ----
    def set_headers(self, headers: Sequence[str]) -> None:
        self._headers = list(headers)
        self.headerDataChanged.emit(
            Qt.Horizontal, 0, max(0, len(self._headers) - 1))

    def set_rows(self, rows: Sequence[Any]) -> None:
        """一次性换数据；只发一个 modelReset，视图只重绘可见区域。"""
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rows(self) -> List[Any]:
        return self._rows

    def row_at(self, row: int) -> Optional[Any]:
        return self._rows[row] if 0 <= row < len(self._rows) else None
