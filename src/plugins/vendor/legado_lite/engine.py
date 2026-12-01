# -*- coding: utf-8 -*-
"""阅读（Legado）书源规则轻量解析器。

设计目标：用项目已有的 bs4 + lxml，覆盖阅读书源里绝大多数规则写法，
且不引入 quickjs / httpx / jsonpath_ng 等与宿主冲突的依赖。

支持范围
--------
* JSOUP Default：class.x / id.x / tag.x / text.x / children / all + 索引
* CSS：@css: 前缀，或 .x / #x / tag 简写
* XPath：// 或 @XPath: 前缀
* JSONPath：$. / @json: 前缀（常用点号、[*]、递归下降）
* 正则：规则本身是正则（findall），或 ##正则##替换 净化
* @ 链、索引 .0 / [-1]、{{}} 模板、|| && %% 连接、@@ 取列表

不支持：js: / <js> 代码块、webView、登录脚本、复杂 JSONPath 过滤表达式。
遇到不支持的写法会返回空值并在 warnings 里记录，不会让整次解析崩溃。
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag, NavigableString

try:
    from lxml import etree as _lxml_etree
except ImportError:  # lxml 是项目打包依赖，正常不会出现；保留兜底
    _lxml_etree = None


class RuleError(Exception):
    """规则解析失败。"""


_CONTENT_GETTERS = {
    "text", "html", "all", "href", "src", "ownText", "textNodes", "tag",
}

_INDEX_RE = re.compile(r"^(-?\d+)$")
_SLICE_RE = re.compile(r"^(-?\d+)?:(-?\d+)?(?::(-?\d+))?$")
_TAG_INDEX_RE = re.compile(r"^(class|id|tag|text|children|all)\.(.+)$")
_TEMPLATE_RE = re.compile(r"\{\{([^{}]*)\}\}")


def parse_request_url(rule: str) -> Tuple[str, Dict[str, Any]]:
    """把阅读 URL 规则拆成 (url, options)。

    阅读允许 ``url,{"headers":{...},"charset":"gbk","method":"POST"}``；
    这里只取静态 JSON 选项，``<js>`` 动态选项不解析（返回空 options）。
    """
    text = str(rule or "").strip()
    if "<js>" in text or "@js:" in text:
        # 动态 URL 规则交由调用方记录 warning；这里尽力剥掉 js 段
        text = re.sub(r"<js>.*?</js>", "", text, flags=re.S).strip(" ,\n")
    opts: Dict[str, Any] = {}
    if text.endswith("}") and ",{" in text:
        head, _, tail = text.rpartition(",{")
        try:
            opts = json.loads("{" + tail)
        except Exception:  # noqa: BLE001 - 选项坏掉不影响 URL 本身
            head = text
        else:
            text = head.strip()
    return text.strip(), opts


def _soup(content: Any) -> BeautifulSoup:
    if isinstance(content, BeautifulSoup):
        return content
    if isinstance(content, Tag):
        return content
    if isinstance(content, (bytes, bytearray)):
        return BeautifulSoup(bytes(content), "html.parser")
    return BeautifulSoup(str(content or ""), "html.parser")


def _node_text(node: Any) -> str:
    """jsoup 的 text() 语义：合并空白。"""
    if isinstance(node, NavigableString):
        return str(node).strip()
    if isinstance(node, Tag):
        raw = node.get_text(" ", strip=True)
        return re.sub(r"[ \t\r\f\v]+", " ", raw).strip()
    return str(node or "").strip()


def _node_html(node: Any) -> str:
    if isinstance(node, Tag):
        return node.decode_contents()
    if isinstance(node, NavigableString):
        return str(node)
    return str(node or "")


def _slice_nodes(nodes: List[Any], token: str) -> List[Any]:
    """应用索引 token：.0 / [0] / [-1] / [1:3] / [::-1]。"""
    t = token.strip()
    if t.startswith(".") and _INDEX_RE.match(t[1:]):
        t = t[1:]
    if t.startswith("[") and t.endswith("]"):
        t = t[1:-1]
        if t.startswith("!"):  # [!0,2] 排除写法：只取补集
            excluded = set()
            for part in t[1:].split(","):
                m = _INDEX_RE.match(part.strip())
                if m:
                    excluded.add(int(m.group(1)))
            return [n for i, n in enumerate(nodes) if i not in excluded]
        if ":" in t:
            m = _SLICE_RE.match(t)
            if not m:
                return nodes
            a, b, step = m.groups()
            nodes = nodes[slice(int(a) if a else None,
                                int(b) if b else None,
                                int(step) if step else None)]
            return nodes
        parts = []
        for part in t.split(","):
            m = _INDEX_RE.match(part.strip())
            if m:
                idx = int(m.group(1))
                parts.append(nodes[idx] if -len(nodes) <= idx < len(nodes) else None)
        return [n for n in parts if n is not None]
    m = _INDEX_RE.match(t)
    if m:
        idx = int(m.group(1))
        if -len(nodes) <= idx < len(nodes):
            return [nodes[idx]]
        return []
    return nodes


def _default_selector(token: str, doc: Any) -> List[Any]:
    """JSOUP Default 选择器：class.x / id.x / tag.x / text.x / children / all。"""
    root = _soup(doc)
    token = token.strip()

    if token in ("children", "all"):
        if isinstance(root, Tag):
            return (list(root.children) if token == "children" else [root])
        return []

    # 允许索引作为首段：.1 / [1] 等价于 children[1]
    if token.startswith("[") or (token.startswith(".") and token[1:].isdigit()):
        return _slice_nodes(list(root.children) if isinstance(root, Tag) else [], token)

    m = _TAG_INDEX_RE.match(token)
    if not m:
        # CSS 简写：.class / #id，允许尾部 .0 / [-1] 索引
        if token[:1] in (".", "#"):
            idx = ""
            im = re.search(r"(?:\.(-?\d+)|(\[-?\d+(?:,-?\d+)*\]))$", token)
            if im:
                idx = im.group(0)
                selector = token[:im.start()]
            else:
                selector = token
            try:
                nodes = list(root.select(selector)) if isinstance(root, (Tag, BeautifulSoup)) else []
            except Exception:  # noqa: BLE001
                nodes = []
            return _slice_nodes(nodes, idx) if idx else nodes
        # 裸标签名（阅读里 tag. 可省略）
        if re.match(r"^[a-zA-Z][\w-]*$", token):
            found = list(root.find_all(token)) if isinstance(root, (Tag, BeautifulSoup)) else []
            return found
        return []

    kind, rest = m.group(1), m.group(2)
    # 把结尾 .0 / [-1] 的索引剥出来
    idx = ""
    im = re.search(r"(?:\.(-?\d+)|(\[-?\d+(?:,-?\d+)*\]|\[-?\d*:-?\d*(?::-?\d+)?\]))$", rest)
    if im:
        idx = im.group(0)
        rest = rest[:im.start()]
    name = rest.strip()

    if kind == "class":
        classes = [c for c in re.split(r"[\s.]+", name) if c]
        selector = "".join("." + c for c in classes) or "*"
        nodes = list(root.select(selector))
    elif kind == "id":
        nodes = list(root.select("#" + name)) if name else []
    elif kind == "tag":
        nodes = list(root.find_all(name)) if name else []
    elif kind == "text":
        nodes = []
        if name:
            for t in root.find_all(string=lambda s: name in str(s)):
                parent = t.parent
                if parent is not None:
                    nodes.append(parent)
    else:  # all
        nodes = [root]

    return _slice_nodes(nodes, idx) if idx else nodes


def _jsonpath(data: Any, path: str) -> List[Any]:
    """够用的 JSONPath：$.a.b / $.a[0] / $.a[*] / $..name。"""
    path = path.strip()
    if path.startswith("@json:"):
        path = path[len("@json:"):]
    if not path.startswith("$"):
        path = "$" + ("" if path.startswith(".") else ".") + path
    if path == "$":
        return [data]

    tokens: List[Tuple[str, str]] = []
    i = 0
    while i < len(path):
        ch = path[i]
        if ch == "$" and i == 0:
            i += 1
            continue
        if ch == ".":
            if path[i + 1:i + 3] == "..":
                tokens.append(("recurse", ""))
                i += 3
                continue
            i += 1
            continue
        if ch == "[":
            j = path.find("]", i)
            if j < 0:
                break
            inner = path[i + 1:j].strip("'\"")
            tokens.append(("index", inner))
            i = j + 1
            continue
        j = i
        while j < len(path) and path[j] not in ".[":
            j += 1
        tokens.append(("key", path[i:j]))
        i = j

    def walk(cur: Any, idx: int) -> List[Any]:
        if idx >= len(tokens):
            return [cur]
        kind, val = tokens[idx]
        out: List[Any] = []
        if kind == "key":
            if isinstance(cur, dict) and val in cur:
                out.extend(walk(cur[val], idx + 1))
            elif isinstance(cur, list) and val == "*":
                for item in cur:
                    out.extend(walk(item, idx + 1))
        elif kind == "index":
            if val == "*" and isinstance(cur, list):
                for item in cur:
                    out.extend(walk(item, idx + 1))
            elif isinstance(cur, list):
                try:
                    k = int(val)
                except ValueError:
                    k = -1
                if -len(cur) <= k < len(cur):
                    out.extend(walk(cur[k], idx + 1))
            elif isinstance(cur, dict) and val in cur:
                out.extend(walk(cur[val], idx + 1))
        elif kind == "recurse":
            def collect(node: Any) -> List[Any]:
                found: List[Any] = []
                if isinstance(node, dict):
                    if val in node:
                        found.append(node[val])
                    for v in node.values():
                        found.extend(collect(v))
                elif isinstance(node, list):
                    for v in node:
                        found.extend(collect(v))
                return found
            for item in collect(cur):
                out.extend(walk(item, idx + 1))
        return out

    return walk(data, 0)


def _xpath(doc: Any, expr: str) -> List[Any]:
    if _lxml_etree is None:
        return []
    try:
        if isinstance(doc, str):
            root = _lxml_etree.HTML(doc)
        elif isinstance(doc, Tag):
            root = _lxml_etree.HTML(str(doc))
        else:
            root = doc
        if root is None:
            return []
        result = root.xpath(expr)
        return list(result) if isinstance(result, list) else [result]
    except Exception:  # noqa: BLE001 - XPath 写错不能中断下载
        return []


class RuleEngine:
    """按一本书源规则解析搜索/详情/目录/正文。"""

    def __init__(self, source: Optional[Dict[str, Any]] = None) -> None:
        self.source = dict(source or {})
        self.warnings: List[str] = []

    # ---------------------------------------------------------------- 模板

    def _warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    def expand(self, text: str, variables: Optional[Dict[str, Any]] = None,
               content: Any = None) -> str:
        """展开 {{...}} 模板。变量优先，其次当作规则求值。"""
        variables = variables or {}

        def repl(m: re.Match) -> str:
            expr = m.group(1).strip()
            if expr in variables:
                return str(variables[expr])
            # 简单字符串拼接：key + '-' + page
            if "+" in expr and not any(c in expr for c in "@#$.()[]{}"):
                parts = [p.strip().strip("'\"") for p in expr.split("+")]
                vals = []
                for p in parts:
                    if p in variables:
                        vals.append(str(variables[p]))
                    elif p.isdigit():
                        vals.append(p)
                    else:
                        vals.append(p)
                return "".join(vals)
            if any(c in expr for c in "@.$/") or expr.startswith(("class", "tag", "id", "text")):
                value = self.eval(expr, content, variables)
                return value[0] if isinstance(value, list) and value else ("" if isinstance(value, list) else str(value))
            return ""

        return _TEMPLATE_RE.sub(repl, str(text or ""))

    # ---------------------------------------------------------------- 求值

    def eval(self, rule: Any, content: Any = None,
             variables: Optional[Dict[str, Any]] = None,
             as_list: bool = False):
        """求值一条规则，返回字符串（as_list=False）或字符串列表。

        :param rule: 阅读规则字符串
        :param content: HTML 字符串/Tag/bs4 对象，或 JSON 对象
        :param variables: {{}} 变量
        :param as_list: True 时返回全部结果（等价规则开头的 @@）
        """
        variables = variables or {}
        text = str(rule or "").strip()
        if not text:
            return [] if as_list else ""

        # @@ 取列表
        list_mode = as_list
        while text.startswith("@@"):
            list_mode = True
            text = text[2:].strip()

        # ## 净化/替换：放在连接符之前拆，避免正则里的 || 被误切
        replace_rules: List[Tuple[str, str]] = []
        parts = text.split("##")
        if len(parts) >= 2:
            text = parts[0]
            for i in range(1, len(parts), 2):
                pattern = parts[i]
                repl = parts[i + 1] if i + 1 < len(parts) else ""
                replace_rules.append((pattern, repl))

        # 连接符
        connector = ""
        for sep in ("&&", "%%", "||"):
            if sep in text:
                connector = sep
                break
        chains = [c.strip() for c in text.split(connector) if c.strip()] if connector else [text]

        results: List[str] = []
        for chain in chains:
            values = self._eval_chain(chain, content, variables)
            for pattern, repl in replace_rules:
                # pattern 是正则本身，不能展开 {{}}（否则会把变量值当正则误删正文）
                repl = self.expand(repl, variables, content)
                if not pattern:
                    values = [repl] * len(values) if values else [repl]
                    continue
                try:
                    values = [re.sub(pattern, repl, v, flags=re.S) for v in values]
                except re.error as exc:
                    self.warnings.append(f"正则替换无效: {pattern} ({exc})")
            results.extend(values)
            if connector == "||" and results:
                break

        if connector == "%%":
            # 交错取值：列表1[0],列表2[0],列表1[1]...
            per = [self._eval_chain(c, content, variables) for c in chains]
            results = []
            for i in range(max((len(x) for x in per), default=0)):
                for group in per:
                    if i < len(group):
                        results.append(group[i])

        if list_mode:
            return [v for v in results if v not in (None, "")]
        return results[0] if results else ""

    def _eval_chain(self, chain: str, content: Any,
                    variables: Dict[str, Any]) -> List[str]:
        """执行一条 @ 链，返回字符串列表。"""
        if not chain:
            return []
        if "<js>" in chain or "@js:" in chain:
            self.warnings.append("不支持 JS 规则（已跳过）: " + chain[:60])
            return []
        if "{{" in chain and chain.strip().startswith("{{") and chain.strip().endswith("}}") \
                and "@" not in chain:
            return [self.expand(chain, variables, content)]

        tokens = [t.strip() for t in chain.split("@") if t.strip() != ""]
        if not tokens:
            return []
        # 模板整体包住链：https://x{{@@class.a@src}}
        if "{{" in tokens[0]:
            expanded = self.expand(chain, variables, content)
            return [expanded] if expanded else []

        nodes: List[Any] = []
        first = tokens[0]
        # 单独一个取值词（href / text / src ...）：直接对当前节点取值，
        # 不能当成标签选择器，否则 chapterUrl="href" 会永远取到空。
        if len(tokens) == 1 and first in _CONTENT_GETTERS:
            value = self._get_content(content, first)
            return [str(value)] if value not in (None, "") else []
        is_json = isinstance(content, (dict, list)) or first.startswith(("$.", "@json:"))
        if is_json:
            data = content if isinstance(content, (dict, list)) else _try_json(content)
            nodes = _jsonpath(data, first)
        elif first.startswith("//") or first.startswith("@XPath:"):
            expr = first[len("@XPath:"):] if first.startswith("@XPath:") else first
            nodes = _xpath(content, expr)
            # XPath 节点转字符串
            if nodes and _lxml_etree is not None and all(
                    hasattr(n, "itertext") for n in nodes):
                nodes = ["".join(n.itertext()).strip() for n in nodes]
        elif first.startswith("@css:"):
            nodes = list(_soup(content).select(first[len("@css:"):]))
        else:
            nodes = _default_selector(first, content)

        for token in tokens[1:]:
            if token in _CONTENT_GETTERS:
                nodes = [self._get_content(n, token) for n in nodes]
                nodes = [n for n in nodes if n not in (None, "")]
                continue
            new_nodes: List[Any] = []
            for node in nodes:
                if isinstance(node, str) and (
                        token.startswith(".") or _INDEX_RE.match(token)
                        or (token.startswith("[") and token.endswith("]"))):
                    new_nodes.extend(_slice_nodes([node], token))
                    continue
                if token.startswith(("class.", "id.", "tag.", "text.",
                                     "children", "all", ".")) or _INDEX_RE.match(token) \
                        or (token.startswith("[") and token.endswith("]")):
                    picked = _slice_nodes([node], token) if (
                        _INDEX_RE.match(token) or token.startswith("[") or
                        (token.startswith(".") and token[1:].isdigit())) else [node]
                    for p in picked:
                        new_nodes.extend(_default_selector(token, p) if not (
                            _INDEX_RE.match(token) or token.startswith("[") or
                            (token.startswith(".") and token[1:].isdigit())) else [p])
                    continue
                if "(" in token or ".*" in token or "\\d" in token:
                    try:
                        new_nodes.extend(re.findall(token, str(node), flags=re.S))
                    except re.error:
                        self.warnings.append("正则无效: " + token[:60])
                    continue
                # 退化为 CSS 子元素选择器
                new_nodes.extend(list(_soup(node).select(token)))
            nodes = new_nodes

        out: List[str] = []
        for n in nodes:
            if isinstance(n, (dict, list)):
                out.append(json.dumps(n, ensure_ascii=False))
            elif isinstance(n, Tag) or isinstance(n, NavigableString):
                out.append(_node_text(n))
            else:
                out.append(str(n))
        return [v for v in out if v not in (None, "")]

    @staticmethod
    def _get_content(node: Any, getter: str) -> Any:
        if isinstance(node, dict):
            if getter in node:
                return node[getter]
            if getter == "text":
                return node.get("text") or node.get("name") or ""
            return ""
        if isinstance(node, (NavigableString, str)):
            s = str(node)
            if getter == "text":
                return re.sub(r"<[^>]+>", "", s).strip()
            if getter == "html":
                return s
            return ""
        if not isinstance(node, Tag):
            return ""
        if getter == "text":
            return _node_text(node)
        if getter in ("html", "all"):
            return _node_html(node)
        if getter == "ownText":
            return "".join(str(c) for c in node.children
                           if isinstance(c, NavigableString)).strip()
        if getter == "textNodes":
            return "".join(str(c) for c in node.children
                           if isinstance(c, NavigableString))
        if getter == "tag":
            return node.name
        return node.get(getter, "")

    # ---------------------------------------------------------------- 列表

    def eval_nodes(self, list_rule: Any, content: Any,
                   variables: Optional[Dict[str, Any]] = None) -> List[Any]:
        """求值列表规则（bookList / chapterList），返回节点列表。"""
        variables = variables or {}
        text = str(list_rule or "").strip()
        if not text:
            return []
        if "<js>" in text or "@js:" in text:
            self.warnings.append("不支持 JS 列表规则（已跳过）")
            return []
        text = re.sub(r"^-", "", text)  # 前导 - 表示倒序，下面统一处理
        reverse = str(list_rule or "").strip().startswith("-")

        # 列表规则一般是选择器本身，直接走 chain
        prefix = ""
        if text.startswith(("@css:", "@XPath:", "//", "$.", "@json:")):
            prefix = text.split("@", 1)[0] if text.startswith("@") else ""

        is_json = isinstance(content, (dict, list)) or text.startswith(("$.", "@json:"))
        nodes: List[Any] = []
        if is_json:
            data = content if isinstance(content, (dict, list)) else _try_json(content)
            nodes = _jsonpath(data, text)
        elif text.startswith("//") or text.startswith("@XPath:"):
            expr = text[len("@XPath:"):] if text.startswith("@XPath:") else text
            nodes = _xpath(content, expr)
        elif text.startswith("@css:"):
            nodes = list(_soup(content).select(text[len("@css:"):]))
        elif ":" in text and not text.startswith(("class.", "id.", "tag.", "text.")) \
                and re.search(r"[\(\)\*]", text):
            # AllInOne 正则：把捕获组当作节点
            try:
                nodes = list(re.findall(text, str(content), flags=re.S))
            except re.error:
                nodes = []
        else:
            nodes = _default_selector(text, content)

        if reverse:
            nodes = list(reversed(nodes))
        return nodes

    def eval_field(self, rule: Any, node: Any,
                   variables: Optional[Dict[str, Any]] = None) -> str:
        """在单个列表节点上取字段值。"""
        value = self.eval(rule, node, variables)
        return value[0] if isinstance(value, list) and value else ("" if isinstance(value, list) else str(value))

    # ---------------------------------------------------------------- URL

    def book_url(self, node: Any, rule: Any, source_url: str) -> str:
        url = self.eval_field(rule, node) or (node.get("href") if isinstance(node, dict) else "")
        return urljoin(source_url, url) if url else ""

    def search_url(self, key: str, page: int, variables: Optional[Dict] = None) -> Tuple[str, Dict]:
        raw = str(self.source.get("searchUrl") or "")
        raw = self.expand(raw, {"key": key, "page": page, **(variables or {})})
        url, opts = parse_request_url(raw)
        base = str(self.source.get("bookSourceUrl") or "")
        if base and not url.startswith(("http://", "https://")):
            url = urljoin(base, url)
        return url, opts

    def detail_url(self, url: str, variables: Optional[Dict] = None) -> Tuple[str, Dict]:
        raw = self.expand(url, variables or {})
        return parse_request_url(raw)

    def toc_url(self, detail: Dict, book_url: str) -> str:
        raw = str(detail.get("tocUrl") or "")
        if not raw:
            return book_url
        raw = self.expand(raw, detail)
        url, _ = parse_request_url(raw)
        return urljoin(book_url, url) if url and not url.startswith("http") else (url or book_url)


def _try_json(content: Any) -> Any:
    if isinstance(content, (dict, list)):
        return content
    try:
        return json.loads(str(content))
    except Exception:  # noqa: BLE001
        return {}
