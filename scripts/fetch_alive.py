#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从外部订阅链接提取直播源，单独生成 playlists/alive.m3u。

与 daily.yml 里内嵌的合并脚本完全独立：
* 不读 config/sources.json，不改动 all.m3u 及各分类文件；
* 不做连通性探测（订阅方已筛过一轮，本地只做结构清洗与去重）；
* 抓取失败或结果异常时保留上一次的 alive.m3u，退出码 1，
  由工作流的 continue-on-error 兜住，不影响主流程。

用法：
    python scripts/fetch_alive.py
    python scripts/fetch_alive.py --url <订阅地址> --output playlists/alive.m3u
    python scripts/fetch_alive.py --min-lines 500
"""

from __future__ import annotations

import argparse
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = 'https://iptv.592020.dpdns.org/q?c=RAtCsCfkXR&i=0&r=0'
DEFAULT_OUTPUT = 'playlists/alive.m3u'
USER_AGENT = 'my-tv-sources/4.0 (+alive-fetch)'
TIMEOUT = 30
RETRY = 2
MAX_BYTES = 16 * 1024 * 1024

# 与 daily.yml 保持同一套推广口径
PROMO_BLOCK_DOMAINS = (
    'jiduo.me', '3116598.xyz', 'bkpcp.top', '061899.xyz',
    'jdshipin.com', 'gongdian.top',
)
PROMO_BLOCK_PATH_KEYWORDS = ('/ku9/js/web.js', 'tuiliu.php', '/tvod/iptv.php')
PROMO_BLOCK_QUERY = ('n=tttt',)

GROUP_RE = re.compile(r'group-title="([^"]*)"', re.I)
NAME_RE = re.compile(r'^(?P<head>[^,]*),(?P<name>.*)$')

# 输出顺序：央视 → 卫视 → 地方台 → 港澳台 → 国际 → 其他
GROUP_ORDER = ('央视', '卫视', '地方台', '港澳台频道', '国际频道', '其他')
URL_SCHEMES = ('http://', 'https://', 'rtmp://', 'rtsp://', 'rtp://', 'udp://', 'rtp2://')


def is_promo_url(url: str, depth: int = 0) -> bool:
    """推广 / 引流 / 恶意跳转判定，规则与每日合并脚本一致。"""
    if depth > 3:
        return False
    lowered = url.strip().lower()
    if not lowered:
        return True

    for keyword in PROMO_BLOCK_PATH_KEYWORDS:
        if keyword in lowered:
            return True
    for query in PROMO_BLOCK_QUERY:
        if query in lowered:
            return True

    # # 片段里再嵌一层地址的情况
    if '#' in lowered:
        tail = lowered.split('#', 1)[1]
        if '://' in tail and is_promo_url(tail, depth + 1):
            return True

    if not (lowered.startswith('http://') or lowered.startswith('https://')):
        return False

    host = lowered.split('://', 1)[1].split('/', 1)[0].split('?', 1)[0]
    host = host.split('@')[-1].split(':')[0]
    if not host:
        return True
    # 假主机名（无点、非 IP、非 localhost）基本都是引流跳板
    if '.' not in host and host not in ('localhost',):
        return True
    for domain in PROMO_BLOCK_DOMAINS:
        if host == domain or host.endswith('.' + domain):
            return True
    return False


def fetch(url: str) -> str:
    last_error = None
    for attempt in range(RETRY + 1):
        try:
            request = urllib.request.Request(
                url,
                headers={'User-Agent': USER_AGENT, 'Accept': '*/*'},
            )
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError('响应超过 %d 字节上限' % MAX_BYTES)
            return raw.decode('utf-8-sig', errors='replace')
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            last_error = error
            if attempt < RETRY:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError('抓取失败: %s' % last_error)


def parse(text: str):
    """产出 (meta 行, 名称, 附加指令行, url)。"""
    meta = ''
    name = ''
    extra = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith('#EXTINF'):
            meta = line
            match = NAME_RE.match(line)
            name = (match.group('name') if match else '').strip()
            extra = []
            continue
        if line.startswith('#'):
            if name and line.startswith(('#EXTVLCOPT', '#EXTHTTP', '#KODIPROP', '#EXTVLC')):
                extra.append(line)
            continue
        if not meta:
            continue
        yield meta, name, extra, line
        meta, name, extra = '', '', []


def group_of(meta: str) -> str:
    match = GROUP_RE.search(meta)
    group = (match.group(1) if match else '').strip()
    return group or '其他'


# 台标 / EPG 统一走可用的 GitHub 代理（ghfast.top 等经常失效）
ASSET_PROXY = 'https://gh-proxy.org/'
ASSET_ATTR = re.compile(r'(tvg-logo|tvg-url|x-tvg-url|url-tvg)="([^"]*)"', re.I)
ASSET_PROXIES = ('gh-proxy.org', 'ghfast.top', 'ghproxy.net', 'gh-proxy.com',
                 'mirror.ghproxy.com', 'gh.llkk.cc', 'ghproxy.cc', 'ghps.cc',
                 'ghproxy.homeboyc.cn', 'gh.api.99988866.xyz')
ASSET_GITHUB = ('raw.githubusercontent.com', 'github.com', 'gist.githubusercontent.com',
                'objects.githubusercontent.com', 'codeload.github.com')


def asset_host(url: str) -> str:
    if not url.lower().startswith('http'):
        return ''
    try:
        netloc = url.split('://', 1)[1].split('/', 1)[0].split('?', 1)[0]
    except IndexError:
        return ''
    return netloc.split('@')[-1].split(':')[0].lower()


def fix_asset(url: str) -> str:
    lowered = url.lower()
    for old in ASSET_PROXIES:
        prefix = 'https://' + old + '/'
        if lowered.startswith(prefix):
            inner = url[len(prefix):]
            if asset_host(inner) in ASSET_GITHUB:
                return ASSET_PROXY + inner
            return url
    if asset_host(url) in ASSET_GITHUB:
        return ASSET_PROXY + url
    return url


def fix_assets(meta: str) -> str:
    return ASSET_ATTR.sub(lambda m: m.group(1) + '="' + fix_asset(m.group(2)) + '"', meta)


def build(text: str):
    """返回 (输出文本, 统计)。"""
    entries = []
    seen = set()
    stats = {'total': 0, 'promo': 0, 'bad_url': 0, 'dup': 0, 'empty_name': 0}

    for meta, name, extra, url in parse(text):
        stats['total'] += 1
        meta = fix_assets(meta)
        if not url.lower().startswith(URL_SCHEMES):
            stats['bad_url'] += 1
            continue
        if is_promo_url(url):
            stats['promo'] += 1
            continue
        if not name:
            stats['empty_name'] += 1
            continue
        fingerprint = (name, url)
        if fingerprint in seen:
            stats['dup'] += 1
            continue
        seen.add(fingerprint)
        entries.append((group_of(meta), meta, name, extra, url))

    # URL 完全重复的只保留第一条
    unique = []
    used_urls = set()
    for item in entries:
        if item[4] in used_urls:
            stats['dup'] += 1
            continue
        used_urls.add(item[4])
        unique.append(item)

    def sort_key(item):
        group = item[0]
        rank = GROUP_ORDER.index(group) if group in GROUP_ORDER else len(GROUP_ORDER)
        return rank, group if rank == len(GROUP_ORDER) else ''

    ordered = sorted(unique, key=sort_key)  # sorted 稳定，组内保持原顺序

    lines = ['#EXTM3U']
    for group, meta, _name, extra, url in ordered:
        if not GROUP_RE.search(meta):
            meta = '%s group-title="%s"' % (meta, group)
        lines.append(meta)
        lines.extend(extra)
        lines.append(url)

    stats['kept'] = len(ordered)
    stats['groups'] = {}
    for group, *_ in ordered:
        stats['groups'][group] = stats['groups'].get(group, 0) + 1
    return '\n'.join(lines) + '\n', stats


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='从订阅链接提取直播源，生成 playlists/alive.m3u')
    parser.add_argument('--url', default=DEFAULT_URL, help='订阅地址')
    parser.add_argument('--output', default=DEFAULT_OUTPUT, help='输出文件')
    parser.add_argument('--min-lines', type=int, default=200,
                        help='低于该条数视为异常，保留旧文件（默认 200）')
    args = parser.parse_args(argv)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    try:
        text = fetch(args.url)
    except RuntimeError as error:
        print('[alive] %s，保留原文件 %s' % (error, output), file=sys.stderr)
        return 1

    if '#EXTM3U' not in text[:4096]:
        print('[alive] 响应不是 M3U（缺少 #EXTM3U 头），保留原文件', file=sys.stderr)
        return 1

    content, stats = build(text)
    if stats['kept'] < args.min_lines:
        print('[alive] 仅解析到 %d 条，低于阈值 %d，保留原文件'
              % (stats['kept'], args.min_lines), file=sys.stderr)
        return 1

    output.write_text(content, encoding='utf-8', newline='\n')

    summary = ', '.join('%s %d' % (group, count) for group, count in stats['groups'].items())
    print('[alive] 源 %d 条 → 保留 %d 条（去重 %d，推广 %d，非法 %d，空名 %d）'
          % (stats['total'], stats['kept'], stats['dup'], stats['promo'],
             stats['bad_url'], stats['empty_name']))
    print('[alive] 分类：%s' % summary)
    print('[alive] 已写入 %s（%d 字节，未做连通性探测）' % (output, output.stat().st_size))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())