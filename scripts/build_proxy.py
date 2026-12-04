#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""为 playlists/*.m3u 各生成一份走 GitHub 代理的副本（*-proxy.m3u）。

用途：国内网络直连 raw.githubusercontent.com 经常打不开，台标（tvg-logo）和
少量托管在 GitHub 上的播放列表会加载失败。本脚本把列表里的 GitHub 直链
统一改写为「代理前缀 + 原地址」，输出文件名加 -proxy 后缀，原文件不动。

处理范围：
* 裸 GitHub 直链（raw.githubusercontent.com / github.com / gist ...）→ 加代理前缀；
* 已挂旧代理（ghfast.top 等）的地址 → 换成脚本指定的代理前缀；
* 其它地址原样保留。

用法：
    python scripts/build_proxy.py
    python scripts/build_proxy.py --proxy https://gh-proxy.org/
    GH_PROXY=https://ghfast.top/ python scripts/build_proxy.py
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

DEFAULT_PROXY = os.environ.get('GH_PROXY') or 'https://gh-proxy.org/'
PLAYLIST_DIR = Path('playlists')
SUFFIX = '-proxy'

# 需要代理的原始主机
GH_HOSTS = {
    'raw.githubusercontent.com',
    'github.com',
    'gist.github.com',
    'gist.githubusercontent.com',
    'objects.githubusercontent.com',
    'codeload.github.com',
    'github.io',
}

# 常见 GitHub 反代，命中后统一换成目标代理
KNOWN_PROXIES = (
    'gh-proxy.org', 'ghfast.top', 'ghproxy.net', 'gh-proxy.com',
    'mirror.ghproxy.com', 'ghproxy.cc', 'gh.llkk.cc',
    'gh.api.99988866.xyz', 'ghproxy.homeboyc.cn', 'ghps.cc',
)

URL_RE = re.compile(r'https?://[^\s"\'<>|]+')


def host_of(url: str) -> str:
    try:
        netloc = url.split('://', 1)[1].split('/', 1)[0].split('?', 1)[0]
    except IndexError:
        return ''
    return netloc.split('@')[-1].split(':')[0].lower()


def rewrite(url: str, proxy: str) -> str:
    """把单个 GitHub 地址改写成走 proxy；非 GitHub 地址原样返回。"""
    lowered = url.lower()

    # 已挂代理：剥掉旧代理，判断内层是不是 GitHub
    for old in KNOWN_PROXIES:
        prefix = 'https://' + old + '/'
        if lowered.startswith(prefix):
            inner = url[len(prefix):]
            if inner.lower().startswith('http') and host_of(inner) in GH_HOSTS:
                return proxy + inner
            return url

    if host_of(url) in GH_HOSTS:
        return proxy + url
    return url


def process(path: Path, proxy: str):
    text = path.read_text(encoding='utf-8-sig', errors='replace')
    counter = {'hit': 0}

    def repl(match):
        original = match.group(0)
        replaced = rewrite(original, proxy)
        if replaced != original:
            counter['hit'] += 1
        return replaced

    output = URL_RE.sub(repl, text)
    if not output.endswith('\n'):
        output += '\n'
    target = path.with_name(path.stem + SUFFIX + '.m3u')
    target.write_text(output, encoding='utf-8', newline='\n')
    return counter['hit'], target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='生成走 GitHub 代理的播放列表副本')
    parser.add_argument('--proxy', default=DEFAULT_PROXY, help='代理前缀，默认 %s' % DEFAULT_PROXY)
    parser.add_argument('--dir', default=str(PLAYLIST_DIR), help='列表目录')
    args = parser.parse_args(argv)

    proxy = args.proxy.strip()
    if not proxy.endswith('/'):
        proxy += '/'
    if not (proxy.startswith('https://') or proxy.startswith('http://')):
        print('[proxy] 代理前缀必须是 http(s) 地址：%s' % proxy, file=sys.stderr)
        return 1

    directory = Path(args.dir)
    sources = sorted(p for p in directory.glob('*.m3u') if not p.stem.endswith(SUFFIX))
    if not sources:
        print('[proxy] %s 下没有可处理的 m3u' % directory, file=sys.stderr)
        return 1

    total = 0
    for source in sources:
        hit, target = process(source, proxy)
        total += hit
        print('[proxy] %-24s → %-26s 改写 %d 处' % (source.name, target.name, hit))
    print('[proxy] 完成：%d 个文件，共改写 %d 个 GitHub 地址，代理前缀 %s' % (len(sources), total, proxy))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())