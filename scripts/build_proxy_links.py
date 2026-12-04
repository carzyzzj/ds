#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动生成 playlists/proxy.m3u —— 本项目各列表的订阅地址汇总（含备份线路）。

背景：国内直连 raw.githubusercontent.com 经常不通，所以每个列表给出多条
GitHub 代理线路，任意一条能用即可，内容完全一致。

线路按实测速度排序（2026-12 测于广东移动宽带）：
    1. gh-proxy.com     ~1.7s
    2. gh-proxy.org     ~2.4s
    3. ghproxy.net      ~2-9s
    4. jsDelivr CDN     ~3.0s（走 gh/ 路径，缓存约 12 小时）

已排除：
    ghfast.top / mirror.ghproxy.com / gh.llkk.cc / ghproxy.cc  长期超时
    ghproxy.cfd    302 跳转到广告站
    gh-proxy.net   返回 554 字节假内容
    raw.gitmirror.com 无响应

用法：
    python scripts/build_proxy_links.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = 'carzyzzj/ds'
BRANCH = 'main'
RAW = 'https://raw.githubusercontent.com/%s/refs/heads/%s/playlists/%%s.m3u' % (REPO, BRANCH)
JSDELIVR = 'https://cdn.jsdelivr.net/gh/%s@%s/playlists/%%s.m3u' % (REPO, BRANCH)

# (线路名, 地址模板)；模板里 %s 是列表名（不带扩展名）
ROUTES = (
    ('gh-proxy.com', 'https://gh-proxy.com/' + RAW),
    ('gh-proxy.org', 'https://gh-proxy.org/' + RAW),
    ('ghproxy.net', 'https://ghproxy.net/' + RAW),
    ('jsDelivr', JSDELIVR),
)

# 输出顺序与显示名
LISTS = (
    ('all', '全量'),
    ('cctv', '央视'),
    ('local', '地方台'),
    ('hmt', '港澳台'),
    ('international', '国际'),
    ('other', '其他'),
    ('alive', '精选'),
)

HEADER = (
    '#EXTM3U',
    '# DS1 订阅地址汇总 —— 每个列表给出 %d 条线路，任选一条，内容完全一致' % len(ROUTES),
    '# 线路自上而下按实测速度排序，第一条不通就换下一条；原始直链：',
    '#   ' + RAW.replace('%s', '{列表名}'),
    '# 本文件由 scripts/build_proxy_links.py 自动生成，请勿手改',
)


def build(directory: Path) -> tuple[str, int]:
    lines = list(HEADER)
    emitted = 0
    for slug, label in LISTS:
        if not (directory / (slug + '.m3u')).exists():
            continue
        for index, (route, template) in enumerate(ROUTES, 1):
            url = template % slug
            lines.append('#EXTINF:-1 group-title="%s",%s | %s%s'
                         % (label, label, slug, '' if index == 1 else ' · ' + route))
            lines.append(url)
            emitted += 1
    return '\n'.join(lines) + '\n', emitted


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='生成 playlists/proxy.m3u 订阅地址汇总')
    parser.add_argument('--dir', default='playlists', help='列表目录')
    parser.add_argument('--output', default='playlists/proxy.m3u', help='输出文件')
    args = parser.parse_args(argv)

    directory = Path(args.dir)
    if not directory.is_dir():
        print('[proxy] 找不到目录 %s' % directory, file=sys.stderr)
        return 1

    content, emitted = build(directory)
    if not emitted:
        print('[proxy] %s 下没有可用的 m3u，保留原文件' % directory, file=sys.stderr)
        return 1

    Path(args.output).write_text(content, encoding='utf-8', newline='\n')
    print('[proxy] 已写入 %s：%d 条订阅地址（%d 个列表 × %d 条线路）'
          % (args.output, emitted, emitted // len(ROUTES), len(ROUTES)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())