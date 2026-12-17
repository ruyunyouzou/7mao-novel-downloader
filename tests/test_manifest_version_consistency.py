# -*- coding: utf-8 -*-
"""回归：升级版本号时 update-manifest 的下载渠道必须同步跟上。

v6.1.0 的升级提交只改了 ``version`` / ``notes``，漏改 ``channels`` 里的
三个镜像直链，仍然指向 v6.0.31。用户看到「当前版本 v6.1.0」，点镜像下载
却又被拉回旧版。这里把「版本号与下载渠道一致」固化成断言，防止再添这种
升级时漏改链接的新 bug。
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from gui.version import APP_VERSION

MANIFEST = os.path.join(ROOT, "update-manifest.json")


def _manifest() -> dict:
    with open(MANIFEST, encoding="utf-8") as f:
        return json.load(f)


def test_manifest_版本与代码单一真源一致():
    assert _manifest()["version"] == APP_VERSION


def test_manifest_所有镜像下载链接指向当前版本():
    ver = _manifest()["version"]
    tag = f"v{ver}"
    asset = f"_Windows_v{ver}.zip"
    urls = [
        ch.get("url", "")
        for ch in _manifest().get("channels", [])
        if "/releases/download/" in ch.get("url", "")
    ]
    assert urls, "manifest 至少应保留一条直接下载渠道"
    for url in urls:
        assert f"/download/{tag}/" in url, f"渠道仍指向旧版本：{url}"
        assert url.endswith(asset), f"渠道资产名与版本不符：{url}"
