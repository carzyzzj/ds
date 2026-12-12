#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动生成 playlists/proxy.m3u —— 本项目各列表的订阅地址汇总（含备份线路）。

背景：国内直连 raw.githubusercontent.com 经常不通，所以每个列表给出多条
GitHub 代理线路，任意一条能用即可，内容完全一致。

每次生成前先实测一遍候选代理：用本仓库真实的 cctv.m3u 走一遍代理，校验
HTTP 200 + 内容以 #EXTM3U 开头 + 长度接近原文，再按耗时排序取最快的几条。
代理换域名、挂掉、返回假内容都能自动发现，不用手改列表。

用法：
    python scripts/build_proxy_links.py                 # 实测后取最快 3 条
    python scripts/build_proxy_links.py --routes 4      # 多留一条备份
    python scripts/build_proxy_links.py --no-test       # 不联网，用内置顺序
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = 'carzyzzj/ds'
BRANCH = 'main'
RAW_PATH = '%s/refs/heads/%s/playlists/{slug}.m3u' % (REPO, BRANCH)
RAW = 'https://raw.githubusercontent.com/' + RAW_PATH


def _proxy(prefix: str) -> str:
    """前缀型代理：https://x/ + 原始地址。"""
    return prefix + 'https://raw.githubusercontent.com/' + RAW_PATH


def _mirror(host: str) -> str:
    """镜像型代理：直接把 raw 域名换掉，路径照抄。"""
    return 'https://' + host + '/' + RAW_PATH


# 候选线路：(名字, 地址模板)，模板里 {slug} 换成列表名
CANDIDATES = (
    ('gh-proxy.com', _proxy('https://gh-proxy.com/')),
    ('gh-proxy.org', _proxy('https://gh-proxy.org/')),
    ('ghproxy.net', _proxy('https://ghproxy.net/')),
    ('ghfast.top', _proxy('https://ghfast.top/')),
    ('ghproxy.cc', _proxy('https://ghproxy.cc/')),
    ('gh.llkk.cc', _proxy('https://gh.llkk.cc/')),
    ('mirror.ghproxy.com', _proxy('https://mirror.ghproxy.com/')),
    ('ghps.cc', _proxy('https://ghps.cc/')),
    ('ghproxy.homeboyc.cn', _proxy('https://ghproxy.homeboyc.cn/')),
    ('gh.api.99988866.xyz', _proxy('https://gh.api.99988866.xyz/')),
    ('gh.xxooo.cf', _proxy('https://gh.xxooo.cf/')),
    ('hub.whtrys.space', _proxy('https://hub.whtrys.space/')),
    ('gh-proxy.net', _proxy('https://gh-proxy.net/')),
    ('ghproxy.cfd', _proxy('https://ghproxy.cfd/')),
    ('ghproxy.im', _proxy('https://ghproxy.im/')),
    ('ghp.ci', _proxy('https://ghp.ci/')),
    ('ghproxy.link', _proxy('https://ghproxy.link/')),
    ('gh-proxy.io', _proxy('https://gh-proxy.io/')),
    ('filemiku', _proxy('https://gh.filemiku.com/')),
    ('ghproxy.1888866.xyz', _proxy('https://ghproxy.1888866.xyz/')),
    ('gitproxy.click', _proxy('https://gitproxy.click/')),
    ('gh.ddlc.top', _proxy('https://gh.ddlc.top/')),
    ('gh-proxy.lol', _proxy('https://gh-proxy.lol/')),
    ('gh.jasonzeng.dev', _proxy('https://gh.jasonzeng.dev/')),
    ('ghproxy.monkeyray.net', _proxy('https://ghproxy.monkeyray.net/')),
    ('raw.gitmirror.com', _mirror('raw.gitmirror.com')),
    ('hub.gitmirror.com', _mirror('hub.gitmirror.com')),
)

# 全部候选都不可用时的兜底顺序（历史长期可用的三条）
DEFAULT_ROUTES = (
    ('gh-proxy.org', _proxy('https://gh-proxy.org/')),
    ('gh-proxy.com', _proxy('https://gh-proxy.com/')),
    ('ghproxy.net', _proxy('https://ghproxy.net/')),
)

PROBE_TIMEOUT = 10
PROBE_RETRY = 1
PROBE_USER_AGENT = 'my-tv-sources/4.0 (+proxy-check)'
ROUTES_KEPT = 3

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


def probe(url: str, expect_bytes: int):
    """实测一条线路：返回 (是否可用, 耗时秒, 说明)。"""
    started = time.monotonic()
    try:
        request = urllib.request.Request(url, headers={'User-Agent': PROBE_USER_AGENT})
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT) as response:
            status = response.status
            body = response.read(4 * 1024 * 1024 + 1) if status == 200 else b''
        elapsed = time.monotonic() - started
    except urllib.error.HTTPError as error:
        return False, 0.0, 'HTTP %d' % error.code
    except Exception as error:  # noqa: BLE001
        return False, 0.0, type(error).__name__

    if status != 200:
        return False, 0.0, 'HTTP %d' % status
    text = body.decode('utf-8', errors='replace').lstrip('\ufeff')
    if not text.startswith('#EXTM3U'):
        return False, elapsed, '返回的不是 m3u（%d 字节）' % len(body)
    # 代理可能返回旧版本或缺尾巴，长度差太多就不可信
    if len(body) < expect_bytes * 0.5:
        return False, elapsed, '内容偏短（%d/%d 字节）' % (len(body), expect_bytes)
    return True, elapsed, '%d 字节' % len(body)


def pick_routes(directory: Path, keep: int):
    """并发实测所有候选，返回 (线路列表, 说明文本)。"""
    slug = 'cctv' if (directory / 'cctv.m3u').exists() else 'all'
    expect = (directory / (slug + '.m3u')).stat().st_size
    targets = [(name, template.format(slug=slug)) for name, template in CANDIDATES]

    measured = {}
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        jobs = {pool.submit(probe, url, expect): name for name, url in targets}
        for future in as_completed(jobs):
            measured[jobs[future]] = future.result()

    # 失败的重试一轮：网络抖动导致误杀比选到慢线路代价大
    retry = [(name, template.format(slug=slug)) for name, template in CANDIDATES
             if not measured[name][0]]
    if retry:
        with ThreadPoolExecutor(max_workers=len(retry)) as pool:
            jobs = {pool.submit(probe, url, expect): name for name, url in retry}
            for future in as_completed(jobs):
                ok, elapsed, note = future.result()
                if ok:
                    measured[jobs[future]] = (ok, elapsed, note)

    # 严格按耗时排序，只有耗时几乎相同（0.05s 内）才按候选表顺序定先后
    order = {name: i for i, (name, _) in enumerate(CANDIDATES)}
    # 首包常带冷启动/限流抖动，可用的再测一次取较小值，排序更接近日常表现
    warm = [name for name, data in measured.items() if data[0]]
    if warm:
        with ThreadPoolExecutor(max_workers=len(warm)) as pool:
            jobs = {pool.submit(probe, dict(CANDIDATES)[name].format(slug=slug), expect): name
                    for name in warm}
            for future in as_completed(jobs):
                name = jobs[future]
                ok, elapsed, _ = future.result()
                if ok and elapsed < measured[name][1]:
                    measured[name] = (True, elapsed, measured[name][2])

    healthy = sorted([(data[1], order[name], name) for name, data in measured.items() if data[0]],
                     key=lambda row: (round(row[0], 2), row[1]))
    for name, template in CANDIDATES:
        ok, elapsed, note = measured[name]
        print('[proxy] %-22s %s' % (name, '%.2fs %s' % (elapsed, note) if ok else '不可用 ' + note))

    picked = healthy[:keep]
    if picked:
        routes = [(name, dict(CANDIDATES)[name]) for _, _, name in picked]
        detail = '、'.join('%s %.2fs' % (name, latency) for latency, _, name in picked)
        where = 'GitHub Actions 海外机房' if os.environ.get('GITHUB_ACTIONS') else '本机'
        note = '线路为生成时实测结果（%d/%d 可用，按快慢排序，实测于%s）：%s' % (
            len(healthy), len(measured), where, detail)
    else:
        routes = list(DEFAULT_ROUTES)[:keep]
        note = '本次实测候选全部不可用，已回退到内置顺序'
        print('[proxy] 警告：%d 条候选全部不可用，回退内置线路' % len(measured), file=sys.stderr)
    return routes, note


def build(directory: Path, routes, note: str) -> tuple[str, int]:
    header = [
        '#EXTM3U',
        '# DS1 订阅地址汇总 —— 每个列表给出 %d 条线路，任选一条，内容完全一致' % len(routes),
        '# 线路自上而下按实测速度排序，第一条不通就换下一条；原始直链：',
        '#   ' + RAW.replace('{slug}', '{列表名}'),
        '# ' + note,
        '# 本文件由 scripts/build_proxy_links.py 自动生成，请勿手改',
    ]
    lines = list(header)
    emitted = 0
    for slug, label in LISTS:
        if not (directory / (slug + '.m3u')).exists():
            continue
        for index, (route, template) in enumerate(routes, 1):
            url = template.format(slug=slug)
            lines.append('#EXTINF:-1 group-title="%s",%s | %s%s'
                         % (label, label, slug, '' if index == 1 else ' · ' + route))
            lines.append(url)
            emitted += 1
    return '\n'.join(lines) + '\n', emitted


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='生成 playlists/proxy.m3u 订阅地址汇总')
    parser.add_argument('--dir', default='playlists', help='列表目录')
    parser.add_argument('--output', default='playlists/proxy.m3u', help='输出文件')
    parser.add_argument('--routes', type=int, default=ROUTES_KEPT,
                        help='保留几条线路（默认 %d）' % ROUTES_KEPT)
    parser.add_argument('--no-test', action='store_true', help='不实测，直接用内置顺序')
    args = parser.parse_args(argv)

    directory = Path(args.dir)
    if not directory.is_dir():
        print('[proxy] 找不到目录 %s' % directory, file=sys.stderr)
        return 1

    keep = max(1, args.routes)
    if args.no_test:
        routes = list(DEFAULT_ROUTES)[:keep]
        note = '本次未实测，使用内置线路顺序'
    else:
        routes, note = pick_routes(directory, keep)

    content, emitted = build(directory, routes, note)
    if not emitted:
        print('[proxy] %s 下没有可用的 m3u，保留原文件' % directory, file=sys.stderr)
        return 1

    Path(args.output).write_text(content, encoding='utf-8', newline='\n')
    print('[proxy] 已写入 %s：%d 条订阅地址（%d 个列表 × %d 条线路）'
          % (args.output, emitted, emitted // len(routes), len(routes)))
    for name, template in routes:
        print('[proxy]   %s → %s' % (name, template.format(slug='cctv')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
