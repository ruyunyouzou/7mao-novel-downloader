"""
微信读书核心封装：只读同步（官方 Agent Gateway）+ 本地书导入（网页 Cookie 传书）。

两类能力、两套凭据，互不混用：

1. 书架 / 阅读进度同步 —— 官方 Agent Skill
   POST https://i.weread.qq.com/api/agent/gateway
   Header: Authorization: Bearer wrk-xxx
   Body:   {"api_name": "/shelf/sync", "skill_version": "1.0.6", ...}
   业务参数平铺，不能包在 params 里。

2. 本地书导入微信读书 —— 网页端传书（Cookie）
   GET  https://i.weread.qq.com/cos/getcredential?name=<书名>&from=
   PUT  https://<bucket>.cos.accelerate.myqcloud.com/<ObjectName>
        （COS v5 签名，仅签 host；x-cos-security-token；先零字节预热再流式上传；CRC64 校验）
   POST https://i.weread.qq.com/cos/notify?name=<文件名>&path=<ObjectName>&cancel=0
   注意：/cos/notify 不可重放；成功仅代表已提交解析，入架由服务端异步完成。

参考：微信读书官方 weread-skills v1.0.6、OlibTauri weread/import.rs 实现。
仅供个人学习与自用同步，请遵守微信读书服务条款。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from .thread_session import ThreadLocalSession
from .user_agents import DESKTOP_CHROME_120
from .weread_login import VERSION_HEADERS, WeReadMobileSession

# ---------------------------------------------------------------- 常量

GATEWAY_URL = "https://i.weread.qq.com/api/agent/gateway"
SKILL_VERSION = "1.0.6"
I_WEREAD = "https://i.weread.qq.com"
SUPPORTED_FORMATS = (".epub", ".pdf", ".txt", ".mobi", ".azw3")
MAX_SIZE_MB = 200

UA_WEB = DESKTOP_CHROME_120


class WeReadError(Exception):
    """微信读书接口错误。"""


# ---------------------------------------------------------------- 工具

def parse_cookie(cookie_str: str) -> Dict[str, str]:
    """把浏览器复制的整段 Cookie 解析为字典。"""
    result: Dict[str, str] = {}
    for part in (cookie_str or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            result[k] = v
    return result


def cookie_is_valid(cookies: Dict[str, str]) -> bool:
    """ Cookie 至少需要 wr_vid + wr_skey。"""
    return bool(cookies.get("wr_vid") and cookies.get("wr_skey"))


# ---------------------------------------------------------------- CRC64

# 生成 CRC64/XZ 查表（COS x-cos-hash-crc64ecma 使用该多项式）
_CRC64_POLY = 0xC96C5795D7870F42
_CRC64_TABLE: Optional[List[int]] = None


def _crc64_table() -> List[int]:
    global _CRC64_TABLE
    if _CRC64_TABLE is not None:
        return _CRC64_TABLE
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ (_CRC64_POLY if crc & 1 else 0)
        table.append(crc)
    _CRC64_TABLE = table
    return table


def crc64(data: bytes, crc: int = 0) -> int:
    """增量 CRC64/XZ 计算。"""
    table = _crc64_table()
    crc ^= 0xFFFFFFFFFFFFFFFF
    for b in data:
        crc = table[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFFFFFFFFFF


# ---------------------------------------------------------------- COS v5 签名

def cos_authorization(
    secret_id: str, secret_key: str, object_name: str,
    host: str, expired_time: int,
) -> Tuple[str, int, int]:
    """生成 COS v5 签名（仅签 host），返回 (Authorization, start, end)。"""
    now = int(time.time())
    start = max(0, now - 60)
    end = min(now + 3600, int(expired_time) - 1)
    if end <= start:
        end = start + 3600
    key_time = f"{start};{end}"

    sign_key = hmac.new(
        secret_key.encode("utf-8"), key_time.encode("utf-8"), hashlib.sha1
    ).hexdigest()

    # 对象名按段 URI 编码，保证以 / 开头
    uri = "/" + "/".join(
        urllib.parse.quote(seg, safe="-_.!~*'()") for seg in object_name.split("/") if seg != ""
    )
    http_string = f"put\n{uri}\n\nhost={host}\n"
    http_str_sha1 = hashlib.sha1(http_string.encode("utf-8")).hexdigest()
    string_to_sign = f"sha1\n{key_time}\n{http_str_sha1}\n"
    signature = hmac.new(
        sign_key.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1
    ).hexdigest()

    auth = (
        "q-sign-algorithm=sha1"
        f"&q-ak={secret_id}"
        f"&q-sign-time={key_time}"
        f"&q-key-time={key_time}"
        "&q-header-list=host"
        "&q-url-param-list="
        f"&q-signature={signature}"
    )
    return auth, start, end


# ---------------------------------------------------------------- 笔记本字段归一化

def normalize_notebook_book(b: Dict[str, Any]) -> Dict[str, Any]:
    """把 ``/user/notebooks`` 的单条书目归一化成卡片/统计所需字段。

    官方 Agent Gateway 的实际结构里，``bookId`` / ``noteCount`` /
    ``reviewCount`` / ``bookmarkCount`` 在条目顶层，而 ``title`` / ``author`` /
    ``cover`` 嵌在 ``book`` 子对象里。旧代码直接读顶层 ``title``，导致书名显示
    「未命名」、封面退回首字占位，但划线数量正常。这里统一把嵌套字段提升到
    顶层；顶层已有非空值时保留（兼容接口未来平铺字段的情况）。
    """
    if not isinstance(b, dict):
        return {}
    item: Dict[str, Any] = dict(b)
    nested = item.get("book") or item.get("bookInfo") or {}
    if not isinstance(nested, dict):
        nested = {}
    for key in ("title", "author", "cover"):
        if not str(item.get(key) or "").strip():
            val = nested.get(key)
            if val is not None:
                item[key] = val
    if not str(item.get("bookId") or "").strip():
        nested_id = str(nested.get("bookId") or "").strip()
        if nested_id:
            item["bookId"] = nested_id
    return item


# ---------------------------------------------------------------- 只读同步客户端

class WeReadClient:
    """官方 Agent Gateway 客户端（只读：书架 / 进度 / 书籍信息）。"""

    def __init__(self, api_key: str, timeout: int = 12) -> None:
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        # 线程本地 Session：仪表盘并发拉取时每个工作线程复用自己的 TCP 连接
        # （requests.Session 非线程安全，故用 thread-local 而非实例共享）。
        self._sess_pool = ThreadLocalSession(requests.Session)

    def _session(self) -> requests.Session:
        return self._sess_pool.get()

    def call(self, api_name: str, **params: Any) -> Dict[str, Any]:
        if not self.api_key:
            raise WeReadError("尚未配置微信读书 API Key（wrk- 开头）")
        body: Dict[str, Any] = {
            "api_name": api_name,
            "skill_version": SKILL_VERSION,
        }
        body.update(params)
        try:
            resp = self._session().post(
                GATEWAY_URL,
                json=body,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "qimao-gui/1.0 weread-skills/1.0.6",
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise WeReadError(f"请求失败：{exc}") from exc

        err = data.get("errcode", data.get("errCode", 0))
        try:
            err_int = int(err)
        except (TypeError, ValueError):
            err_int = 0
        if err_int != 0:
            raise WeReadError(str(data.get("errmsg") or data.get("errMsg") or f"错误码 {err}"))
        return data

    def get_shelf(self) -> Dict[str, Any]:
        """同步书架，返回 {'books': [...], 'albums': [...], 'total': n}。"""
        data = self.call("/shelf/sync")
        books = data.get("books") or []
        albums = data.get("albums") or []
        mp = data.get("mp")
        total = len(books) + len(albums) + (1 if mp else 0)
        return {"books": books, "albums": albums, "total": total, "raw": data}

    def get_progress(self, book_id: str) -> Dict[str, Any]:
        """获取单本书阅读进度。progress 为 0-100 整数。"""
        data = self.call("/book/getprogress", bookId=book_id)
        book = data.get("book") or {}
        return {
            "bookId": book_id,
            "progress": int(book.get("progress") or 0),
            "chapterUid": book.get("chapterUid", ""),
            "chapterOffset": book.get("chapterOffset", 0),
            "updateTime": book.get("updateTime", 0),
            "readingTime": int(book.get("recordReadingTime") or 0),
            "finishTime": book.get("finishTime"),
        }

    def get_book_info(self, book_id: str) -> Dict[str, Any]:
        return self.call("/book/info", bookId=book_id)

    # ------------------------------------------------------------ 阅读数据仪表盘

    def get_readdata(self, mode: str = "overall", base_time: int = 0) -> Dict[str, Any]:
        """阅读统计详情。mode: weekly/monthly/annually/overall。

        注意：所有时长字段单位为秒（totalReadTime / dayAverageReadTime /
        readTimes 的 value / preferCategory[].readingTime / preferTime[]）。
        """
        return self.call("/readdata/detail", mode=mode, baseTime=base_time)

    def get_notebooks(self) -> Dict[str, Any]:
        """笔记本概览（所有有笔记的书）。noteCount=划线数，reviewCount=想法数。"""
        data = self.call("/user/notebooks")
        books = [normalize_notebook_book(b) for b in (data.get("books") or [])]
        total = int(data.get("totalNoteCount") or 0)
        if not total:
            total = sum(
                int(b.get("reviewCount") or 0)
                + int(b.get("noteCount") or 0)
                + int(b.get("bookmarkCount") or 0)
                for b in books
            )
        return {"books": books, "total": total, "raw": data}

    def get_notes(self, book_id: str) -> List[Dict[str, Any]]:
        """单本书的个人想法/点评（注意接口参数是小写 bookid）。"""
        data = self.call("/review/list/mine", bookid=book_id, count=50)
        result: List[Dict[str, Any]] = []
        for item in (data.get("reviews") or []):
            rv = (item.get("review") or {}) if isinstance(item, dict) else {}
            content = str(rv.get("content") or "").strip()
            if not content:
                continue
            result.append({
                "content": content,
                "abstract": str(rv.get("abstract") or ""),
                "chapter": str(rv.get("chapterName") or ""),
                "time": int(rv.get("createTime") or 0),
                "star": int(rv.get("star") or 0),
            })
        return result

    def get_highlights(self, book_id: str) -> List[Dict[str, Any]]:
        """单本书的划线内容（已自动过滤书签）。"""
        data = self.call("/book/bookmarklist", bookId=book_id)
        items = data.get("updated") or []
        chapters = {str(c.get("chapterUid")): c.get("title", "") for c in (data.get("chapters") or [])}
        result: List[Dict[str, Any]] = []
        for it in items:
            text = str(it.get("markText") or "").strip()
            if not text:
                continue
            result.append({
                "text": text,
                "book_id": str(it.get("bookId") or book_id),
                "chapter": chapters.get(str(it.get("chapterUid")), ""),
                "time": int(it.get("createTime") or 0),
            })
        book = data.get("book") or {}
        if book:
            for item in result:
                item.setdefault("title", str(book.get("title") or ""))
                item.setdefault("author", str(book.get("author") or ""))
        return result


# ---------------------------------------------------------------- 仪表盘数据聚合

def build_dashboard(client: WeReadClient) -> Dict[str, Any]:
    """一次拉取并整理仪表盘所需数据。任何子接口失败都不影响其它模块。

    网络请求分两批并发执行（原来为 10 次串行，网关 RTT 累加造成明显延迟）：
      批 1（互相独立）：weekly / overall / shelf / notebooks
      批 2（依赖批 1 的 bookId）：progress + 5×highlights
    总耗时从约 10×RTT 降到约 2×RTT。每个工作线程通过 client 的 thread-local
    Session 复用 TCP 连接，进一步减少握手开销。

    返回结构：
    {
      'greeting': str, 'continue': dict|None,
      'today_min': int, 'goal_min': int, 'week_bars': [(label, minutes)],
      'week_total_min', 'week_days',
      'stats': [(label, value, icon)],
      'prefer_titles': [str], 'prefer_categories': [(name, hours, weight)],
      'prefer_time': [(hour_label, seconds)],
      'highlights': [(text, title, author)], 'note_count': int,
      'note_book_count': int, 'note_top': [(title, count)],
      'cover_books': [(title, cover_url)], 'note_month': [(label, count)],
      'note_day_counts': {'YYYY-MM-DD': count},  # 全量划线按真实日期聚合，供逐日趋势与历史月份切换
      'errors': [str],
    }
    """
    result: Dict[str, Any] = {
        "continue": None, "today_min": 0, "goal_min": 0,
        "week_bars": [], "week_total_min": 0, "week_days": 0,
        "stats": [], "prefer_titles": [], "prefer_categories": [],
        "prefer_time": [], "highlights": [], "note_count": 0,
        "note_book_count": 0, "note_top": [],
        "cover_books": [], "note_month": [],
        "note_day_counts": {},  # 全量划线按真实日期聚合（本地时区），历史月份切换零额外请求
        "notebook_books": [],  # 完整笔记本列表，供「书籍笔记」页实时联动
        "errors": [],
        # 顶层接口有几个真的挂了。旧实现只把它们拼进 errors 里当"部分失败"，
        # 于是 API Key 失效 / 网关 500 时界面照样打着「✓ 已同步」，
        # 底下每张卡片全是 0 —— 用户会以为真的读 0 分钟。下面用它来区分
        # 「真的没数据」和「没拿到数据」。
        "failed_keys": [],
        "total_keys": 0,
    }

    errors_lock = threading.Lock()

    def _record_error(label: str, exc: Exception) -> None:
        with errors_lock:
            result["errors"].append(f"{label}：{exc}")

    def from_future(fut, label: str, key: str = ""):
        """从并发任务取结果；失败记入 errors 并回落 None，不影响其它模块。"""
        try:
            return fut.result()
        except Exception as exc:  # noqa: BLE001
            _record_error(label, exc)
            if key:
                result["failed_keys"].append(key)
            return None

    def safe(fn, label):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            _record_error(label, exc)
            return None

    # 单个线程池贯穿两批请求；max_workers=6 覆盖批 2 的最大并发数。
    pool = ThreadPoolExecutor(max_workers=6)
    try:
        # ===== 批 1：4 个互不依赖的顶层接口并发 =====
        f_week = pool.submit(client.get_readdata, "weekly")
        f_overall = pool.submit(client.get_readdata, "overall")
        f_shelf = pool.submit(client.get_shelf)
        f_notebooks = pool.submit(client.get_notebooks)
        week = from_future(f_week, "本周阅读数据", "week")
        overall = from_future(f_overall, "累计阅读数据", "overall") or {}
        shelf = from_future(f_shelf, "书架", "shelf")
        notebooks = from_future(f_notebooks, "笔记本", "notebook")
        result["total_keys"] = 4

        # --- 周 / 总阅读统计（纯计算，无网络）---
        if isinstance(week, dict):
            total = int(week.get("totalReadTime") or 0)
            result["week_total_min"] = total // 60
            result["week_days"] = int(week.get("readDays") or 0)
            times = week.get("readTimes") or {}
            # 按周一到周日排列
            bars = []
            for i, label in enumerate(["一", "二", "三", "四", "五", "六", "日"]):
                day_min = 0
                for key, val in times.items():
                    try:
                        d = time.localtime(int(key))
                        if time.strftime("%w", d) == str((i + 1) % 7):
                            day_min += int(val) // 60
                    except (ValueError, TypeError, OSError):
                        continue
                bars.append((label, day_min))
            result["week_bars"] = bars
            # 今日：取今天日期对应的桶
            today_key = time.strftime("%Y-%m-%d")
            for key, val in times.items():
                try:
                    if time.strftime("%Y-%m-%d", time.localtime(int(key))) == today_key:
                        result["today_min"] += int(val) // 60
                except (ValueError, TypeError, OSError):
                    continue

        # --- 累计统计卡片 ---
        def fmt_hours(seconds: int) -> str:
            # 保留一位小数并去掉末尾的 .0：1414 / 5.5
            return f"{seconds / 3600:.1f}".rstrip("0").rstrip(".") or "0"

        def clean_count(text: str, stat: str = "") -> str:
            """把 readStat 的 counts（"104本" / "2.6条"）转成纯数字串。

            历史缺陷（静默错数据）：原实现只去掉末尾单位，不校验单位是否与
            统计项匹配。「读过」用单位「本」、「笔记」用「条」，一旦服务端把某
            项 counts 换成别的口径（例如「读过」返回 "1.2万本"），
            ``re.sub(r"(本|条|…)$", "")`` 会得到 **"1.2万"**，加上 UI 的「本」
            后缀就显示成「读过 1.2万本」——看上去像一个精确数字，实际上单位
            已经不认识了。这里对「万/亿」做显式换算，并对无法识别的串放弃显示，
            宁可显示「—」也不给一个错的数字。
            """
            raw = str(text or "").strip()
            if not raw:
                return ""
            expected = {"读过": "本", "读完": "本", "笔记": "条"}.get(stat, "")
            m = re.match(r"^([\d.]+)\s*(万|亿)?\s*([本条件天小时次周月年])?$", raw)
            if not m:
                return ""  # 结构不认识：交给调用方显示「—」
            num, scale, unit = m.group(1), m.group(2), m.group(3) or ""
            if unit and expected and unit != expected:
                return ""  # 单位与统计项不符，宁可不显示
            try:
                val = float(num)
            except ValueError:
                return ""
            if scale == "万":
                val *= 10000
            elif scale == "亿":
                val *= 100000000
            if not scale and float(num).is_integer():
                return str(int(val))
            # 带小数：最多留 1 位，去掉末尾 0
            return (f"{val:.1f}".rstrip("0").rstrip(".")) or "0"

        read_stat: Dict[str, str] = {}
        read_stat_keyword: Dict[str, str] = {}
        # 同名统计项可能重复出现（服务端会同时给「读过」和「读完」两条 读过），
        # 先到先得，与旧实现 dict 推导式的行为保持一致。
        for s in (overall.get("readStat") or []):
            if not isinstance(s, dict):
                continue
            stat_name = str(s.get("stat") or "").strip()
            if not stat_name:
                continue
            val_raw = str(s.get("counts") or "").strip()
            if not val_raw:
                continue
            if re.fullmatch(r"[\d.]+(万|亿)?(本|条|天|小时|次|周|月|年)?", val_raw):
                if stat_name not in read_stat:
                    read_stat[stat_name] = clean_count(val_raw, stat_name)
            else:
                # 非计数字段（如 "关键词" → "文学;小说"）不参与数字卡
                read_stat_keyword[stat_name] = val_raw
        # 服务端也可能把同一批条目放在 readStatKeyword 里
        for s in (overall.get("readStatKeyword") or []):
            if isinstance(s, dict) and s.get("stat"):
                read_stat_keyword[str(s["stat"])] = str(s.get("counts") or "").strip()

        def stat_text(name: str) -> str:
            """计数卡文案：认不出的单位显示「—」，绝不给空串（空串会渲染成空白数字）。"""
            return read_stat.get(name) or "—"

        result["stats"] = [
            ("累计阅读", fmt_hours(int(overall.get("totalReadTime") or 0)), "小时", "🕐"),
            ("阅读天数", str(int(overall.get("readDays") or 0)), "天", "📅"),
            ("读过", stat_text("读过"), "本", "📖"),
            ("读完", stat_text("读完"), "本", "✓"),
            ("笔记", stat_text("笔记"), "条", "✎"),
            ("日均阅读", fmt_hours(int(overall.get("dayAverageReadTime") or 0)), "小时", "◷"),
        ]
        result["stat_keywords"] = read_stat_keyword

        # --- 阅读偏好 ---
        titles: List[str] = []
        cat_word = str(overall.get("preferCategoryWord") or "").strip()
        time_word = str(overall.get("preferTimeWord") or "").strip()
        if cat_word:
            titles.append(cat_word)
        if time_word:
            titles.append(time_word)
        result["prefer_titles"] = titles[:2]

        cats = [(
            str(c.get("categoryTitle") or c.get("parentCategoryTitle") or "未分类"),
            round(int(c.get("readingTime") or 0) / 3600, 1),
            float(c.get("val") or 0),
        ) for c in (overall.get("preferCategory") or [])[:5]]
        result["prefer_categories"] = cats

        prefer_time = overall.get("preferTime") or []
        if prefer_time:
            # 接口顺序：从 6 点开始到次日 5 点
            hour_bars = []
            for idx, sec in enumerate(prefer_time[:24]):
                hour = (idx + 6) % 24
                hour_bars.append((f"{hour:02d}", int(sec) // 60))
            result["prefer_time"] = hour_bars

        # ===== 批 2：progress + 5×highlights 并发（依赖批 1 的 bookId）=====
        shelf_books: List[Dict[str, Any]] = []
        if shelf and shelf.get("books"):
            shelf_books = sorted(
                shelf["books"],
                key=lambda b: int(b.get("readUpdateTime") or 0),
                reverse=True,
            )

        prog_future = None
        if shelf_books:
            b = shelf_books[0]
            prog_future = pool.submit(
                client.get_progress, str(b.get("bookId", "")))

        nb_books: List[Dict[str, Any]] = []
        highlight_futures: Dict[str, Any] = {}
        if notebooks:
            result["note_count"] = int(notebooks.get("total") or 0)
            # 供书籍笔记页实时联动：转成卡片所需字段
            result["notebook_books"] = [
                {
                    "bookId": str(b.get("bookId") or ""),
                    "title": str(b.get("title") or ""),
                    "author": str(b.get("author") or ""),
                    "cover": str(b.get("cover") or ""),
                    "noteCount": int(b.get("noteCount") or 0),
                    "reviewCount": int(b.get("reviewCount") or 0),
                    "bookmarkCount": int(b.get("bookmarkCount") or 0),
                }
                for b in (notebooks.get("books") or [])
            ]
            nb_books = sorted(
                notebooks.get("books") or [],
                key=lambda b: int(b.get("noteCount") or 0),
                reverse=True,
            )
            # 划线统计：有划线的书籍数 + 划线最多的前若干本（书名, 划线数）
            books_with_notes = [
                b for b in nb_books if int(b.get("noteCount") or 0) > 0
            ]
            result["note_book_count"] = len(books_with_notes)
            result["note_top"] = [
                (str(b.get("title") or "未命名"), int(b.get("noteCount") or 0))
                for b in books_with_notes[:8]
            ]
            for nb in nb_books[:5]:
                bid = str(nb.get("bookId") or "")
                highlight_futures[bid] = pool.submit(client.get_highlights, bid)

        # 等待批 2 全部完成（此时才用到结果，纯计算部分不受影响）
        prog = from_future(prog_future, "阅读进度") if prog_future is not None else None

        # --- 继续阅读（书架里最近读的一本）+ 书籍封面墙 ---
        if shelf_books:
            b = shelf_books[0]
            result["continue"] = {
                "title": str(b.get("title") or ""),
                "author": str(b.get("author") or ""),
                "cover": str(b.get("cover") or ""),
                "progress": int((prog or {}).get("progress") or 0),
                "reader_link": str(b.get("readerLink") or ""),
                "book_id": str(b.get("bookId") or ""),
            }
            seen = set()
            covers: List[Tuple[str, str]] = []
            for sb in shelf_books:
                t = str(sb.get("title") or "").strip()
                if not t or t in seen:
                    continue
                seen.add(t)
                covers.append((t, str(sb.get("cover") or "")))
                if len(covers) >= 12:
                    break
            result["cover_books"] = covers

        # --- 划线（取有笔记的书里前 5 本，并发拉取后聚合）---
        if notebooks:
            # 月度划线趋势：统计每本书划线时间，按最近 6 个 5 天段聚合
            now_ts = int(time.time())
            day = 5 * 24 * 3600
            buckets = [0] * 6
            for nb in nb_books[:5]:
                bids = str(nb.get("bookId") or "")
                marks = from_future(highlight_futures[bids], "趋势划线")
                if not marks:
                    continue
                for m in marks:
                    try:
                        ts = int(m.get("time") or 0)
                    except (TypeError, ValueError):
                        continue
                    if ts <= 0:
                        continue
                    # 全量按真实日期（本地时区）聚合，供逐日趋势 + 历史月份切换
                    try:
                        dkey = time.strftime("%Y-%m-%d", time.localtime(ts))
                        result["note_day_counts"][dkey] = result["note_day_counts"].get(dkey, 0) + 1
                    except (ValueError, OSError, OverflowError):
                        pass
                    age = now_ts - ts
                    if age < 0 or age >= day * 6:
                        continue
                    idx = 5 - int(age // day)
                    if 0 <= idx < 6:
                        buckets[idx] += 1
                if not result["highlights"]:
                    title = str(nb.get("title") or "")
                    author = str(nb.get("author") or "")
                    for m in marks[:20]:
                        m.setdefault("title", title)
                        m.setdefault("author", author)
                    result["highlights"] = marks
            if any(buckets):
                result["note_month"] = [
                    (tr_month(i), buckets[i]) for i in range(6)
                ]
    finally:
        pool.shutdown(wait=True)

    return result


def tr_month(idx: int) -> str:
    """最近 6 段里第 idx 段的标签（0 最早 → 5 最近）。"""
    from .i18n import tr
    keys = ["weread.m30", "weread.m25", "weread.m20",
            "weread.m15", "weread.m10", "weread.m5"]
    return tr(keys[idx]) if 0 <= idx < len(keys) else ""


def greeting_by_time() -> str:
    """按当前时段返回问候语，复刻截图副标题。

    文案走 i18n：此前是硬编码中文，切到英文/俄文后仪表盘副标题仍是中文。
    """
    from .i18n import tr
    hour = time.localtime().tm_hour
    if 5 <= hour < 11:
        return tr("weread.greet_morning")
    if 11 <= hour < 14:
        return tr("weread.greet_noon")
    if 14 <= hour < 18:
        return tr("weread.greet_afternoon")
    if 18 <= hour < 23:
        return tr("weread.greet_evening")
    return tr("weread.greet_night")


# ---------------------------------------------------------------- 传书（导入）客户端

class WeReadUploader:
    """传书客户端：支持网页 Cookie 与扫码登录态，流程均为凭证 -> COS PUT -> notify。"""

    def __init__(
        self,
        cookie_str: str = "",
        timeout: int = 30,
        mobile_session: Optional[WeReadMobileSession] = None,
    ) -> None:
        self.cookies = parse_cookie(cookie_str)
        self.mobile_session = mobile_session
        self.timeout = timeout
        self.session = requests.Session()
        if mobile_session is not None:
            # 扫码登录得到的是移动端 accessToken，不是网页 wr_skey。
            # 必须走移动端请求头，不能伪装成网页 Cookie。
            headers = dict(VERSION_HEADERS)
            headers.update({
                "vid": mobile_session.vid,
                "accessToken": mobile_session.access_token,
            })
            self.session.headers.update(headers)
        else:
            self.session.headers.update({
                "User-Agent": UA_WEB,
                "Referer": "https://weread.qq.com/web/upload",
                "Origin": "https://weread.qq.com",
            })
            if self.cookies:
                self.session.cookies.update(self.cookies)

    @property
    def auth_mode(self) -> str:
        return "扫码登录态" if self.mobile_session is not None else "网页 Cookie"

    def validate(self) -> None:
        if self.mobile_session is not None:
            session = self.mobile_session
            if not (session.vid and session.access_token and session.refresh_token):
                raise WeReadError("扫码登录态不完整，请重新扫码登录")
            return
        if not cookie_is_valid(self.cookies):
            raise WeReadError("Cookie 缺少 wr_vid / wr_skey，请重新从浏览器复制完整 Cookie")

    def check_login(self) -> bool:
        """快速校验登录态：扫码登录用 /shelf/sync，网页 Cookie 用 /web/shelf/sync。"""
        self.validate()
        try:
            if self.mobile_session is not None:
                resp = self.session.get(
                    f"{I_WEREAD}/shelf/sync",
                    params={"synckey": 0, "teenmode": 0, "album": 1, "onlyBookid": 0},
                    timeout=self.timeout,
                )
                if resp.status_code != 200:
                    return False
                text = resp.text[:500]
                return "errCode\":-2012" not in text and "errcode\":-2012" not in text
            resp = self.session.get(
                f"{I_WEREAD}/web/shelf/sync",
                params={"synckey": 0, "teenmode": 0, "album": 1, "onlyBookid": 0},
                timeout=self.timeout,
            )
            return resp.status_code == 200 and "errCode" not in resp.text[:200]
        except Exception:  # noqa: BLE001
            return False

    def _get_credential(self, name: str) -> Dict[str, Any]:
        """取 COS 上传凭证。"""
        resp = self.session.get(
            f"{I_WEREAD}/cos/getcredential",
            params={"name": name, "from": ""},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise WeReadError(f"获取上传凭证失败：HTTP {resp.status_code}")
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise WeReadError("上传凭证响应不是合法 JSON") from exc
        cred = data.get("Response") or {}
        if not cred:
            # 有些回包直接平铺
            cred = data
        bucket = str(cred.get("Bucket") or cred.get("bucket") or "")
        object_name = str(cred.get("ObjectName") or cred.get("objectName") or "")
        creds = cred.get("Credentials") or {}
        tmp_id = str(creds.get("TmpSecretId") or cred.get("TmpSecretId") or "")
        tmp_key = str(creds.get("TmpSecretKey") or cred.get("TmpSecretKey") or "")
        token = str(creds.get("Token") or cred.get("Token") or "")
        expired = cred.get("ExpiredTime") or cred.get("expiredTime") or 0

        # 安全校验：bucket 仅允许字母数字和 -，防 host 注入
        if not bucket or not all(c.isalnum() or c == "-" for c in bucket):
            raise WeReadError("上传凭证的 Bucket 不合法")
        if not object_name or object_name.startswith("//") or ".." in object_name:
            raise WeReadError("上传凭证的 ObjectName 不合法")
        if not (tmp_id and tmp_key and token):
            raise WeReadError("上传凭证缺少临时密钥（TmpSecretId/TmpSecretKey/Token）")
        return {
            "bucket": bucket,
            "object_name": object_name,
            "secret_id": tmp_id,
            "secret_key": tmp_key,
            "token": token,
            "expired": int(expired),
            "domain": str(cred.get("Domain") or cred.get("domain") or ""),
        }

    def _cos_put(
        self,
        cred: Dict[str, Any],
        file_path: str,
        progress_cb: Optional[Callable[[int], None]] = None,
    ) -> None:
        """COS 直传：先零字节预热，再分块流式上传并做 CRC64 校验。"""
        host = f"{cred['bucket']}.cos.accelerate.myqcloud.com"
        if cred.get("domain"):
            # 用 removeprefix 精确去除协议前缀；lstrip 是按字符集剥离，
            # 会把 static./s3./test. 之类域名的首字母误删
            host = cred["domain"].strip().removeprefix("https://").removeprefix("http://")
            host = host.rstrip("/")
        url = f"https://{host}/{cred['object_name'].lstrip('/')}"

        def make_headers() -> Dict[str, str]:
            auth, _, _ = cos_authorization(
                cred["secret_id"], cred["secret_key"], cred["object_name"],
                host, cred["expired"] or int(time.time()) + 3600,
            )
            return {
                "Authorization": auth,
                "x-cos-security-token": cred["token"],
                "Host": host,
            }

        # 1) 零字节预热：避免首次直接 PUT 出现 CRC/ETag 不一致
        resp = self.session.put(url, data=b"", headers=make_headers(), timeout=self.timeout)
        if resp.status_code != 200:
            raise WeReadError(f"COS 初始化失败：HTTP {resp.status_code}")
        if resp.headers.get("x-cos-hash-crc64ecma", "0") not in ("0", ""):
            raise WeReadError("COS 初始化校验失败，请重试")

        # 2) 分块流式上传（256 KiB），边传边算 CRC
        size = os.path.getsize(file_path)
        done = 0
        crc = 0
        last_resp: Optional[requests.Response] = None  # 最后一次上传响应，含文件 CRC
        chunk = 256 * 1024
        with open(file_path, "rb") as f:
            while True:
                block = f.read(chunk)
                if not block:
                    break
                crc = crc64(block, crc)
                # 每块都需重新签名（时间窗可能跨秒，重签更稳妥）
                last_resp = self.session.put(url, data=block, headers=make_headers(), timeout=self.timeout)
                if last_resp.status_code != 200:
                    raise WeReadError(f"COS 上传失败：HTTP {last_resp.status_code}")
                done += len(block)
                if progress_cb:
                    progress_cb(min(95, int(done * 95 / max(size, 1))))

        # 3) CRC 核对：必须用最后一次上传响应的 CRC（预热响应恒为 0，无校验意义）
        remote = str(last_resp.headers.get("x-cos-hash-crc64ecma", "")) if last_resp is not None else ""
        if remote and remote != "0" and remote != str(crc):
            raise WeReadError("上传内容校验失败，未提交导入，请重试")

    def _notify(self, file_name: str, object_name: str) -> Dict[str, Any]:
        """通知微信读书解析入架（不可重放）。"""
        resp = self.session.post(
            f"{I_WEREAD}/cos/notify",
            params={"name": file_name, "path": object_name, "cancel": 0},
            json={},
            timeout=self.timeout,
        )
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise WeReadError(f"提交解析失败：HTTP {resp.status_code}") from exc
        status = data.get("status")
        if status != 1 and not data.get("bookId"):
            raise WeReadError(f"提交解析未成功：{data.get('errMsg') or data}")
        return data

    def upload(
        self,
        file_path: str,
        progress_cb: Optional[Callable[[int], None]] = None,
    ) -> Dict[str, Any]:
        """导入单个本地文件到微信读书。返回 {'success', 'message', ...}。"""
        self.validate()
        if not os.path.isfile(file_path):
            return {"success": False, "message": f"文件不存在：{file_path}"}
        name = os.path.basename(file_path)
        ext = os.path.splitext(name)[1].lower()
        if ext not in SUPPORTED_FORMATS:
            return {"success": False, "message": f"不支持的格式：{ext}"}
        size_mb = os.path.getsize(file_path) / (1024 * 1024)
        if size_mb > MAX_SIZE_MB:
            return {"success": False, "message": f"文件过大：{size_mb:.1f} MB（上限 {MAX_SIZE_MB} MB）"}
        if progress_cb:
            progress_cb(1)

        try:
            cred = self._get_credential(os.path.splitext(name)[0])
            self._cos_put(cred, file_path, progress_cb)
            data = self._notify(name, cred["object_name"])
            if progress_cb:
                progress_cb(100)
            return {
                "success": True,
                "message": "已提交微信读书解析，请稍后到官方书架查看",
                "book_id": data.get("bookId", ""),
            }
        except WeReadError as exc:
            return {"success": False, "message": str(exc)}
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "message": f"导入失败：{exc}"}
