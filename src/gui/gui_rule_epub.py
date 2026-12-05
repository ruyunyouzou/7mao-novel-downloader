# -*- coding: utf-8 -*-
"""GUI规则：把外部来的「乱 EPUB」用本项目统一的 EPUB 规则重新生成。

用户诉求（原话要点）
--------------------
「从其他地方导入书籍，有的有章题图，有的有章尾图，有的正文规则和我不一样。
 我需要用我们这一套规则（字体、对话高亮、章题章尾图、标题颜色、排版）
 把它重新生成一个 EPUB。只做 EPUB，与 TXT 无关，叫 GUI规则。」

实现方式
--------
不复制/修改 build_txt 的渲染逻辑，而是把外部 EPUB 包装成一个本地
``BookSource``，交给 ``qimao_core.build_txt(fmt="epub", source=...)`` 渲染：

* 只取「书名 / 作者 / 封面 / 章标题 / 正文 / 正文插图」六样东西；
* 外部书的 CSS、章首题图、章末尾图、字体、背景一律丢弃；
* 正文插图转成 ``[[WENKU8IMG:key]]`` 标记，由 build_txt 现有的
  ``_render_body()`` 经 ``get_image()`` 内嵌进新 EPUB；
* 题图/尾图/字体/颜色/对话着色全部由 build_txt 按 GUI 规则重新注入。

因此本模块不含任何排版代码——它只负责「把别人的书读懂，喂给统一渲染器」。
"""

from __future__ import annotations

import base64
import hashlib
import os
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, List, Tuple

from .qimao_core import BookSource

# 与 wenku8_core.wenku8_volumes.IMG_MARK_RE 完全一致的标记格式。
_IMG_MARK = "[[WENKU8IMG:{key}]]"

# 外部书里「装饰性题图/尾图」容器的 class 特征。这些 div 整体丢弃，
# 绝不继承到新书；正文里的 <img> 才是要保留的内容插图。
_DECOR_CLASS_KEYS = (
    "chapter-hero", "chapter-tail", "chapterhero", "chaptertail",
    "hero-image", "tail-image", "heroimage", "tailimage",
    "chapter_header_img", "chapter_footer_img",
    "chapter-header-img", "chapter-footer-img",
    "illustration-header", "illustration-footer",
    # 其它重构工具 / 旧版本的常见写法（用户实测：已重构过的书再次导入时，
    # 章题图残留会被当成正文插图渲染到章名下方）
    "chapter_header", "chapter_footer", "chapterheader", "chapterfooter",
    "chapterimage", "chapter_image", "header_img", "footer_img",
    "headerimg", "footerimg", "title_img", "titleimg", "tailimg",
    "heroimg", "gr-hero", "gr-tail", "gr_hero", "gr_tail",
    "img-title", "img-tail", "插画", "题图", "尾图",
)

# 装饰容器的 id 特征（有些书只用 id 不用 class）
_DECOR_ID_KEYS = (
    "chapter-hero", "chapter-tail", "chapterhero", "chaptertail",
    "hero-image", "tail-image", "heroimage", "tailimage",
    "chapter_header", "chapter_footer", "header_img", "footer_img",
    "title_img", "illustration", "题图", "尾图",
)

# 装饰图片的文件名特征：命中即判定为章题图/尾图，直接丢弃，绝不内嵌为正文插图。
# 注意只匹配文件名而非整条路径，避免把正文插图目录里的普通图片误杀。
_DECOR_IMG_KEYS = (
    "hero_", "hero-", "tail_", "tail-", "chapter_hero", "chapter_tail",
    "chapterhero", "chaptertail", "illustration_header", "illustration_footer",
    "header_img", "footer_img", "title_img", "gr-hero", "gr-tail",
    "题图", "尾图", "插画",
)

# 卷名识别（仅用于给章节补 vol 元数据，让新书能生成「卷→章」嵌套目录）
_VOL_RE = re.compile(r"^\s*(第\s*[0-9一二三四五六七八九十百千零〇两]+\s*[卷部篇]|volume\b)", re.I)
_CHAPTER_RE = re.compile(r"^\s*第\s*[0-9一二三四五六七八九十百千零〇两]+\s*[章节回话話]")


def _first_meta(book, namespace: str, name: str) -> str:
    """取 ebooklib 元数据第一个值（返回 (value, attrs) 结构）。"""
    try:
        rows = book.get_metadata(namespace, name) or []
    except Exception:  # noqa: BLE001
        return ""
    for row in rows:
        if isinstance(row, (tuple, list)) and row:
            value = str(row[0] or "").strip()
            if value:
                return value
        elif isinstance(row, str) and row.strip():
            return row.strip()
    return ""


def _image_ext(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[8:12] == b"WEBP":
        return "webp"
    return "jpg"


def _build_href_map(book) -> Dict[str, Any]:
    """建立 文件名/href → EPUB item 的映射，用于解析 <img src>。"""
    href_map: Dict[str, Any] = {}
    for it in book.get_items():
        names = set()
        raw_values = []
        try:
            raw_values.append(it.get_name())
        except Exception:  # noqa: BLE001
            pass
        raw_values.append(getattr(it, "file_name", ""))
        for value in raw_values:
            if value:
                names.add(str(value))
                names.add(posixpath.basename(str(value)))
        for name in names:
            href_map.setdefault(name, it)
            href_map.setdefault(posixpath.normpath(name), it)
    return href_map


def _image_bytes(src: str, href_map: Dict[str, Any]) -> bytes:
    """把 <img src> 解析成图片字节；data: URI 直接解码，其余查 EPUB 条目。"""
    src = str(src or "").strip()
    if not src:
        return b""
    if src.lower().startswith("data:"):
        try:
            return base64.b64decode(src.split(",", 1)[1])
        except Exception:  # noqa: BLE001
            return b""
    clean = src.split("#", 1)[0].split("?", 1)[0]
    candidates = (clean, posixpath.normpath(clean),
                  posixpath.basename(clean), unquote_safe(clean))
    for key in candidates:
        it = href_map.get(key)
        if it is not None:
            try:
                return it.get_content() or b""
            except Exception:  # noqa: BLE001
                return b""
    return b""


def unquote_safe(value: str) -> str:
    """只做 URL 百分号解码，失败原样返回（避免额外依赖）。"""
    try:
        from urllib.parse import unquote
        return unquote(value)
    except Exception:  # noqa: BLE001
        return value


def _is_decor(tag) -> bool:
    classes = " ".join(str(c) for c in (tag.get("class") or [])).lower()
    ident = str(tag.get("id") or "").lower()
    return (any(key in classes for key in _DECOR_CLASS_KEYS)
            or any(key in ident for key in _DECOR_ID_KEYS)
            or _is_decor_img(str(tag.get("src") or "")))


def _is_decor_img(src: str) -> bool:
    """图片的 src 是否命中「章题图/尾图」文件名特征。"""
    if not src:
        return False
    name = os.path.basename(unquote_safe(str(src))).lower()
    return any(key in name for key in _DECOR_IMG_KEYS)


def _looks_like_image(data: bytes) -> bool:
    """只认常见图片魔数，避免把 XHTML/拦截页当封面写进缓存。"""
    if not data:
        return False
    return (data.startswith(b"\xff\xd8\xff")
            or data.startswith(b"\x89PNG\r\n\x1a\n")
            or data[:6] in (b"GIF87a", b"GIF89a")
            or (len(data) >= 12 and data[8:12] == b"WEBP"))


def _cover_ext(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG"):
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if len(data) >= 12 and data[8:12] == b"WEBP":
        return ".webp"
    return ".img"


def _opf_image_href(zf: zipfile.ZipFile, opf_path: str) -> str:
    """从 EPUB 的 OPF manifest 里挑封面图 href，不解析任何正文 XHTML。"""
    try:
        root = ET.fromstring(zf.read(opf_path))
    except Exception:  # noqa: BLE001
        return ""

    meta_cover_id = ""
    images: Dict[str, str] = {}
    all_items: Dict[str, str] = {}
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1].lower()
        attrs = {k.rsplit("}", 1)[-1].lower(): v for k, v in node.attrib.items()}
        if tag == "meta" and attrs.get("name", "").lower() in ("cover", "cover-image"):
            meta_cover_id = str(attrs.get("content", "") or "")
        elif tag == "item":
            item_id = str(attrs.get("id", "") or "")
            href = str(attrs.get("href", "") or "")
            media = str(attrs.get("media-type", "") or "").lower()
            all_items[item_id] = href
            if media.startswith("image/") or re.search(
                    r"\.(jpe?g|png|gif|webp|bmp)$", href, re.I):
                images[item_id] = href

    # 1) 标准 OPF: <meta name="cover" content="cover-img-id"/>
    if meta_cover_id in images:
        return images[meta_cover_id]
    if meta_cover_id in all_items:
        return all_items[meta_cover_id]

    # 2) 常见 id（用户上传书就是 id="cover.jpg"，旧代码只认 cover-img）
    for item_id in ("cover-img", "cover-image", "coverimage", "cover",
                    "cover.jpg", "cover.jpeg", "cover.png", "coverimg", "gr-cover"):
        if item_id in images:
            return images[item_id]

    # 3) 文件名兜底：cover.jpg 优先于 cover~slim.jpg / back*.jpg
    def score(href: str) -> Tuple[int, str]:
        name = posixpath.basename(unquote_safe(href)).lower()
        if re.fullmatch(r"cover\.(jpe?g|png|gif|webp|bmp)", name):
            return (0, name)
        if "cover" in name and "slim" not in name:
            return (1, name)
        if "cover" in name:
            return (2, name)
        return (9, name)

    if images:
        return sorted(images.values(), key=score)[0]
    return ""


def _zip_member(zf: zipfile.ZipFile, opf_path: str, href: str) -> str:
    """把 OPF 里的相对 href 解析成 zip 成员名，带文件名兜底。"""
    clean = unquote_safe(str(href or "").split("#", 1)[0].split("?", 1)[0]).lstrip("/")
    if not clean:
        return ""
    member = posixpath.normpath(
        clean if clean.startswith("..") else posixpath.join(posixpath.dirname(opf_path), clean))
    names = zf.namelist()
    if member in names:
        return member
    if clean in names:
        return clean
    base = posixpath.basename(member).lower()
    for name in names:
        if posixpath.basename(name).lower() == base:
            return name
    return ""


def extract_epub_cover_bytes(epub_path: str) -> bytes:
    """轻量读取外部 EPUB 封面字节：只读 ZIP 元信息，不解析正文，不阻塞重建。

    用户上传书没有 ``DC:cover`` meta，封面条目 id 也是 ``cover.jpg`` 而非
    ``cover-img``；这里按 OPF meta → 常见 id → 文件名 → 任意图片的顺序兜底。
    """
    path = os.path.abspath(str(epub_path or ""))
    if not path or not os.path.isfile(path):
        return b""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if "META-INF/container.xml" not in names:
                return b""
            try:
                root = ET.fromstring(zf.read("META-INF/container.xml"))
                opf_path = ""
                for node in root.iter():
                    if node.tag.rsplit("}", 1)[-1].lower() == "rootfile":
                        opf_path = str(node.attrib.get("full-path", "") or "")
                        break
            except Exception:  # noqa: BLE001
                opf_path = ""
            if not opf_path:
                opf_path = next((n for n in names if n.lower().endswith(".opf")), "")
            if not opf_path or opf_path not in names:
                return b""

            href = _opf_image_href(zf, opf_path)
            if not href:
                return b""
            member = _zip_member(zf, opf_path, href)
            if not member:
                return b""
            data = zf.read(member) or b""
            return data if _looks_like_image(data) else b""
    except Exception:  # noqa: BLE001
        return b""


def extract_epub_cover_file(epub_path: str, cache_dir: str = "") -> str:
    """把外部 EPUB 封面落到持久缓存文件，供弹窗预览/清晰化/重建复用。"""
    data = extract_epub_cover_bytes(epub_path)
    if not _looks_like_image(data):
        return ""
    root = str(cache_dir or "").strip() or os.path.join(
        os.path.expanduser("~"), ".qimao_gui", "gui_rule_cover")
    try:
        os.makedirs(root, exist_ok=True)
        path = os.path.abspath(str(epub_path or ""))
        st = os.stat(path)
        key = hashlib.sha1(
            f"{path}|{st.st_size}|{getattr(st, 'st_mtime_ns', 0)}".encode("utf-8")
        ).hexdigest()[:16]
        out = os.path.join(root, f"{key}{_cover_ext(data)}")
        if not os.path.isfile(out):
            with open(out, "wb") as fh:
                fh.write(data)
        return out
    except Exception:  # noqa: BLE001
        return ""


class GuiRuleBookSource(BookSource):
    """本地 EPUB 书源：把外部书的内容喂给统一 EPUB 渲染器。

    对外只暴露 BookSource 的四个必需方法 + ``get_image``（正文插图）。
    所有内容在构造时一次性从磁盘读入内存，后续渲染阶段零 I/O。
    """

    source_key = "gui_rule"
    name = "GUI规则"

    def __init__(self, epub_path: str) -> None:
        self.path = os.path.abspath(str(epub_path or ""))
        self._title = ""
        self._author = ""
        self._intro = ""
        self._cover_bytes = b""
        self._catalog: List[Dict[str, Any]] = []
        self._texts: List[str] = []
        self._images: Dict[str, bytes] = {}
        self._parse()

    # ------------------------------------------------------------------ 元信息
    @property
    def cover_bytes(self) -> bytes:
        """外部 EPUB 的封面字节（可能为空，build_txt 会跳过封面）。"""
        return self._cover_bytes

    @property
    def chapter_count(self) -> int:
        return len(self._catalog)

    def fetch_detail(self, book_id: str, session) -> Dict:
        return {
            "title": self._title,
            "author": self._author,
            "intro": self._intro,
            # 封面走 cover_bytes 直接给字节，不留网络 URL
            "cover": "",
        }

    def fetch_catalog(self, book_id: str, session) -> List[Dict]:
        return [dict(ch) for ch in self._catalog]

    def chapter_text(self, ctx, chapter: Dict, session, report) -> str:
        idx = str(chapter.get("id") or "")
        return self._texts[int(idx)] if idx.isdigit() and int(idx) < len(self._texts) else ""

    def get_image(self, url: str) -> bytes:
        """正文插图：build_txt 的 _render_body 会据此内嵌进新 EPUB。"""
        return self._images.get(str(url or ""), b"")

    # ------------------------------------------------------------------ 解析
    def _parse(self) -> None:
        from bs4 import BeautifulSoup, NavigableString
        from ebooklib import epub, ITEM_DOCUMENT

        if not self.path or not os.path.isfile(self.path):
            raise ValueError(f"EPUB 文件不存在：{self.path}")

        book = epub.read_epub(self.path)
        self._title = (_first_meta(book, "DC", "title")
                       or os.path.splitext(os.path.basename(self.path))[0])
        creators = []
        try:
            for row in (book.get_metadata("DC", "creator") or []):
                value = str(row[0] if isinstance(row, (tuple, list)) and row else row or "").strip()
                if value and value not in creators:
                    creators.append(value)
        except Exception:  # noqa: BLE001
            pass
        self._author = ", ".join(creators)
        self._intro = _first_meta(book, "DC", "description")

        # 封面：优先走轻量 OPF 提取器（与规则设置弹窗头图卡同一套判据）。
        # 它同时兼容标准 cover-img、用户上传书的 id=cover.jpg，以及没有
        # DC:cover meta 的常见野生 EPUB；失败再用 ebooklib 做兜底。
        self._cover_bytes = extract_epub_cover_bytes(self.path)
        if not self._cover_bytes:
            all_items = list(book.get_items())
            image_items = [
                it for it in all_items
                if str(getattr(it, "media_type", "") or "").startswith("image/")
            ]
            cover_item = None
            for cid in ("cover-img", "cover-image", "coverimage", "cover",
                        "cover.jpg", "cover.jpeg", "cover.png"):
                try:
                    candidate = book.get_item_with_id(cid)
                except Exception:  # noqa: BLE001
                    candidate = None
                if candidate is not None and str(
                        getattr(candidate, "media_type", "") or "").startswith("image/"):
                    cover_item = candidate
                    break
            if cover_item is None:
                for it in image_items:
                    if "cover" in str(it.get_name() or "").lower():
                        cover_item = it
                        break
            if cover_item is None and image_items:
                cover_item = image_items[0]
            if cover_item is not None:
                try:
                    raw = cover_item.get_content() or b""
                    self._cover_bytes = raw if _looks_like_image(raw) else b""
                except Exception:  # noqa: BLE001
                    self._cover_bytes = b""

        href_map = _build_href_map(book)

        # 按 spine 阅读顺序取正文文档（跳过 nav/toc/cover）
        id_map = {}
        for it in book.get_items_of_type(ITEM_DOCUMENT):
            id_map[str(it.get_id())] = it
        ordered = []
        for spine_item in book.spine:
            sid = spine_item[0] if isinstance(spine_item, tuple) else spine_item
            it = id_map.get(str(sid))
            if it is not None:
                ordered.append(it)
        if not ordered:
            ordered = list(book.get_items_of_type(ITEM_DOCUMENT))

        parsed: List[Tuple[str, str, str]] = []
        for it in ordered:
            name = os.path.basename(str(it.get_name() or "")).lower()
            ident = str(it.get_id()).lower()
            if any(k in name for k in ("nav", "toc", "cover")) or ident in ("nav", "toc", "cover"):
                continue
            try:
                soup = BeautifulSoup(it.get_content(), "html.parser")
            except Exception:  # noqa: BLE001
                continue
            # 纯目录页（含 <nav> 且文本极短）跳过
            if soup.find("nav") and len(soup.get_text(" ", strip=True)) < 120:
                continue

            title, vol, body = self._parse_one(soup, href_map)
            if not body:
                continue
            parsed.append((title, vol, body))

        # 纯图页（扉页/整页插图）不生成章节：去掉插图标记后没有任何文字。
        # 先收集全部文档再统一过滤，这样扉页在开头也能正确跳过；
        # 若整本都是纯图页则全部保留，避免把画册判成空书。
        texted = [row for row in parsed
                  if re.sub(r"\[\[WENKU8IMG:[^\]]+\]\]", "", row[2]).strip()]
        final = texted or parsed
        for title, vol, body in final:
            idx = len(self._texts)
            self._texts.append(body)
            chapter: Dict[str, Any] = {
                "id": str(idx),
                "index": idx + 1,
                "title": title or f"第 {idx + 1} 章",
            }
            if vol:
                chapter["vol"] = vol
            self._catalog.append(chapter)

        if not self._catalog:
            raise ValueError("外部 EPUB 里没有可识别的正文章节")

    def _parse_one(self, soup, href_map: Dict[str, Any]) -> Tuple[str, str, str]:
        """解析一个 XHTML 文档 → (章名, 卷名, 正文纯文本+插图标记)。

        关键：先丢脚本/样式/导航与装饰性题图尾图，再把正文 <img> 换成标记，
        最后才 get_text —— 保证插图标记落在正确的段落位置。
        """
        from bs4 import NavigableString

        for tag in list(soup(["script", "style", "nav"])):
            tag.decompose()
        # 用 CSS 属性选择器一次性挑出装饰容器再 decompose，避免遍历到
        # 已被父节点 decompose 的子元素时访问失效属性。
        for key in _DECOR_CLASS_KEYS:
            for tag in list(soup.select('[class*="%s"]' % key)):
                if getattr(tag, "parent", None) is not None:
                    tag.decompose()
        for key in _DECOR_ID_KEYS:
            for tag in list(soup.select('[id*="%s"]' % key)):
                if getattr(tag, "parent", None) is not None:
                    tag.decompose()

        headings = soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
        chapter_head = next(
            (h for h in headings if "chapter-title" in (h.get("class") or [])), None)
        title = ""
        for h in ([chapter_head] if chapter_head is not None else headings):
            text = " ".join(h.get_text(" ", strip=True).split())
            if text:
                title = text
                break
        if not title and soup.title and soup.title.string:
            title = " ".join(str(soup.title.string).strip().split())

        # 卷名：只在没有显式 chapter-title 时从「第X卷 / Volume X」标题推断
        vol = ""
        if chapter_head is None:
            for h in headings:
                text = " ".join(h.get_text(" ", strip=True).split())
                if _VOL_RE.match(text):
                    vol = text
                    break

        # 标题节点从正文里移除，避免新书里章名重复一遍。
        # 同时：标题「之前」的裸图一律判定为上一版重构注入的章题图——用户实测
        # 已重构过的书再次导入时，这类图没有 class 标记，会被当正文插图落到
        # 章名下方。真正的正文插图永远在标题之后的段落里。
        title_node = None
        if title:
            target = "".join(title.split())
            for h in headings:
                if "".join(h.get_text(" ", strip=True).split()) == target:
                    title_node = h
                    break
        if title_node is not None:
            # 用 id 集合判断「位于标题之前」，避免 decompose 后节点失效
            before_ids = {id(el) for el in title_node.previous_elements}
            for img in list(soup.find_all("img")):
                if id(img) in before_ids:
                    img.decompose()
            title_node.decompose()

        # <br/> 换成换行文本；<img> 换成插图标记
        for br in list(soup.find_all("br")):
            br.replace_with(NavigableString("\n"))
        for img in list(soup.find_all("img")):
            src = str(img.get("src") or "")
            # 文件名命中题图/尾图特征的一律丢弃（有些书没有容器 class）
            if _is_decor_img(src):
                img.decompose()
                continue
            data = _image_bytes(src, href_map)
            if data:
                key = "gr_%04d_%s" % (len(self._images), _image_ext(data))
                self._images[key] = data
                img.replace_with(NavigableString(_IMG_MARK.format(key=key)))
            else:
                img.decompose()

        content = soup.get_text("\n", strip=True)
        lines = [ln.rstrip() for ln in content.splitlines()]
        # 去掉开头可能残留的重复标题行（EPUB 常把标题拆成多行）
        if title:
            norm = lambda s: "".join(str(s).split())
            target = norm(title)
            for n in range(1, min(4, len(lines)) + 1):
                if norm("".join(lines[:n])) == target:
                    lines = lines[n:]
                    break
            else:
                if lines and norm(lines[0]) == target:
                    lines = lines[1:]
        # 折叠 3 行以上空行，保留段落呼吸感但不浪费版面
        body_lines: List[str] = []
        blank = 0
        for line in lines:
            if line.strip():
                blank = 0
                body_lines.append(line)
            else:
                blank += 1
                if blank == 1:
                    body_lines.append("")
        body = "\n".join(body_lines).strip()
        return title, vol, body


def parse_external_epub(path: str) -> GuiRuleBookSource:
    """便捷入口：解析外部 EPUB，返回可直接喂给 build_txt 的书源。"""
    return GuiRuleBookSource(path)
