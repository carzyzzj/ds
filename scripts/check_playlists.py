#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布前自检：不联网、不探测线路，只校验文件结构。

检查项
  1. 首行必须是 #EXTM3U；
  2. #EXTINF 与紧随其后的 URL 必须一一配对（不许缺行、不许空行）；
  3. 同一条 URL 不许被写成两个不同的台名（串台）；
  4. 每条 EXTINF 必须有 tvg-name 与 group-title（播放器靠这两个字段归组）；
  5. URL 里不许出现空白字符（播放器会把尾巴当成另一个地址）；
  6. 同一 tvg-id 的线路必须按「原名 → 线路2 → 线路3」连续编号；
  7. 主分类文件（all/cctv/local/hmt/international/other）不允许缺失或空列表。

用法：python scripts/check_playlists.py [playlists 目录]
退出码 0 通过，1 有问题（有问题时打印全部问题，前 20 条）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REQUIRED = ('all', 'cctv', 'local', 'hmt', 'international', 'other')
# proxy.m3u 是订阅地址索引，不是频道列表，不参与 tvg-* / 线路号校验
NO_TVG = {'proxy'}
STREAM_PREFIXES = ('http://', 'https://', 'rtmp://', 'rtsp://', 'udp://', 'rtp://', 'p3p://', 'mitv://')
LINE_SUFFIX = re.compile(r'^(?P<base>.*?)\s+线路(?P<num>\d+)$')


def channel_name(extinf: str) -> str:
    return extinf.rsplit(',', 1)[-1].strip()


def attr(extinf: str, key: str) -> str:
    match = re.search(r'%s="([^"]*)"' % key, extinf, re.I)
    return match.group(1).strip() if match else ''


def check_file(path: Path, problems: list[str]) -> None:
    rel = path.name
    raw = path.read_text(encoding='utf-8', errors='replace')
    lines = raw.splitlines()
    if not lines or lines[0].strip() != '#EXTM3U':
        problems.append('%s: 首行不是 #EXTM3U' % rel)
        return

    url_owner: dict[str, str] = {}
    seen_ids: dict[str, int] = {}
    strict = path.stem not in NO_TVG
    pending = None
    entries = 0
    for number, line in enumerate(lines[1:], start=2):
        text = line.strip()
        if not text:
            problems.append('%s:%d 空行（播放器会静默出错）' % (rel, number))
            continue
        if text.startswith('#EXTINF'):
            if pending is not None:
                problems.append('%s:%d 上一条 #EXTINF 没有对应 URL' % (rel, number))
            pending = text
            continue
        if text.startswith('#'):
            continue
        if pending is None:
            problems.append('%s:%d URL 缺少 #EXTINF' % (rel, number))
            continue
        if not text.startswith(STREAM_PREFIXES):
            problems.append('%s:%d 无法识别的协议：%s' % (rel, number, text[:40]))
        if re.search(r'\s', text):
            problems.append('%s:%d URL 里含空白字符：%s' % (rel, number, text[:40]))
        name = channel_name(pending)
        if strict and not attr(pending, 'tvg-name'):
            problems.append('%s:%d 缺少 tvg-name：%s' % (rel, number, name))
        if strict and not attr(pending, 'group-title'):
            problems.append('%s:%d 缺少 group-title：%s' % (rel, number, name))
        ident = attr(pending, 'tvg-id')
        if ident and strict:
            seen_ids[ident] = seen_ids.get(ident, 0) + 1
            expected = seen_ids[ident]
            match = LINE_SUFFIX.match(name)
            got = int(match.group('num')) if match else 1
            if got != expected:
                problems.append('%s:%d 线路编号不连续：%s（期望第 %d 条）'
                                % (rel, number, name, expected))
                seen_ids[ident] = got
        entries += 1
        owner = url_owner.get(text)
        if owner is not None and owner != name:
            problems.append('%s:%d 同一 URL 分属两台：「%s」与「%s」' % (rel, number, owner, name))
        else:
            url_owner[text] = name
        pending = None
    if pending is not None:
        problems.append('%s: 文件末尾 #EXTINF 没有 URL' % rel)

    stem = path.stem
    if stem in REQUIRED and entries == 0:
        problems.append('%s: 空列表' % rel)


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else 'playlists')
    if not root.is_dir():
        print('[check] 找不到目录 %s' % root)
        return 1

    problems: list[str] = []
    files = sorted(root.glob('*.m3u'))
    for path in files:
        check_file(path, problems)

    # 缺文件同样算失败：少写一个分类时 glob 根本看不到它
    present = {path.stem for path in files}
    for slug in REQUIRED:
        if slug not in present:
            problems.append('%s.m3u: 文件缺失' % slug)

    report = []
    for path in files:
        text = path.read_text(encoding='utf-8', errors='replace')
        ids = {attr(ln, 'tvg-id') for ln in text.splitlines() if ln.startswith('#EXTINF')}
        entries = text.count('#EXTINF')
        report.append('  %-16s %4d 频道 %5d 条目' % (path.name, len(ids - {''}), entries))
    print('[check] %d 个文件' % len(files))
    print('\n'.join(report))

    if problems:
        print('[check] 发现 %d 个问题：' % len(problems))
        for item in problems[:20]:
            print('  - ' + item)
        return 1
    print('[check] 结构校验通过')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
