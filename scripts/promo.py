#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推广 / 引流 / 跳转包装判定，主列表与精选列表共用一份口径。

改这里就等于同时改了两份产物；不要再往 daily.yml 或 fetch_alive.py 里复制常量。
"""

from __future__ import annotations

import urllib.parse

# 按可注册域族拦截，子域名任意变化都能覆盖
PROMO_BLOCK_DOMAINS = (
    'jiduo.me',        # /api.php?n=tttt token 聚合
    '3116598.xyz',     # 同一套 API 的镜像域名
    'bkpcp.top',       # /tl/tuiliu.php 推流跳转脚本
    '061899.xyz',      # /mg/ 镜像网关
    'jdshipin.com',    # /TVOD/iptv.php 网页聚合站
    'gongdian.top',    # 同类跳转壳
)
PROMO_BLOCK_PATH_KEYWORDS = (
    '/ku9/js/web.js',  # 指向网页的 JS 壳
    'tuiliu.php',      # 推流跳转脚本
    '/tvod/iptv.php',  # 网页聚合站入口
)
PROMO_BLOCK_QUERY = ('n=tttt',)


def is_promo_url(url: str, depth: int = 0) -> bool:
    """识别推广 / 广告 / 跳转包装链接：域族 + 路径 + 查询签名 + 假主机名 + 片段递归。"""
    if depth > 3:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:  # noqa: BLE001
        return True
    scheme = (parsed.scheme or '').lower()
    host = (parsed.hostname or '').lower()

    if scheme in ('http', 'https'):
        if not host or ('.' not in host and ':' not in host and host != 'localhost'):
            return True                      # http://A/... 这类假主机名
        for block in PROMO_BLOCK_DOMAINS:
            if host == block or host.endswith('.' + block):
                return True

    path = (parsed.path or '').lower()
    if any(keyword in path for keyword in PROMO_BLOCK_PATH_KEYWORDS):
        return True
    query = (parsed.query or '').lower()
    if any(sig in query for sig in PROMO_BLOCK_QUERY):
        return True

    fragment = (parsed.fragment or '').strip()
    if fragment.lower().startswith(('http://', 'https://')) and is_promo_url(fragment, depth + 1):
        return True
    return False
