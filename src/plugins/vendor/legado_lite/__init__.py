# -*- coding: utf-8 -*-
"""轻量阅读书源内核（内置实现，随插件分发）。

只依赖项目已有的 beautifulsoup4 / lxml / requests，不引入 quickjs、httpx、
jsonpath_ng 等会与宿主程序冲突的第三方包。规则语法覆盖阅读 App 书源里最常用
的子集：JSOUP Default / CSS / XPath / JSONPath / 正则，@ 链、索引、## 替换、
{{}} 模板、|| && 连接。
"""

from .engine import RuleEngine, RuleError, parse_request_url
from .store import SourceStore
from .source import LegadoBookSource

__all__ = ["RuleEngine", "RuleError", "parse_request_url",
           "SourceStore", "LegadoBookSource"]
