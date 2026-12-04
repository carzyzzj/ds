#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从外部订阅提取直播源，生成 playlists/alive.m3u。

特点：
* 源清单放在 config/alive-sources.json，想加源只要往 sources 数组里加一条，
  不用改代码（url 和本地 path 都支持，enabled 为 false 可临时停用）；
* 同一频道有多条源时拆成独立条目：首条用原名，其余加「线路2 / 线路3 …」后缀，
  播放器里能逐条切换。
* 不做连通性探测，只做结构清洗、推广过滤与去重；
* 单个源失败只跳过该源，全部失败或结果过少才保留上一次的 alive.m3u，退出码 1。

用法：
    python scripts/fetch_alive.py                    # 读 config/alive-sources.json
    python scripts/fetch_alive.py --url <订阅地址>    # 临时单源，不读配置
    python scripts/fetch_alive.py --only 精选 --only 备用
    python scripts/fetch_alive.py --min-lines 500 --max-routes 4
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tvnaming import (PROVINCES, REGION_RANK, format_display, natural_key,  # noqa: E402
                      normalize_name, split_region)

DEFAULT_CONFIG = 'config/alive-sources.json'
DEFAULT_OUTPUT = 'playlists/alive.m3u'
DEFAULT_STATE = 'reports/alive-state.json'
DEFAULT_ALIASES = 'config/alive-aliases.json'
DEFAULT_MIN_LINES = 30        # 没有历史记录时的绝对下限
DEFAULT_MIN_RATIO = 0.5       # 本次结果不足「各源历史合计 × 该比例」即视为异常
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
GROUP_ORDER = ('央视', '央视频', '卫视', '地方台', '港澳台频道', '国际频道', '其他')
URL_SCHEMES = ('http://', 'https://', 'rtmp://', 'rtsp://', 'rtp://', 'udp://', 'rtp2://')
EXTRA_PREFIX = ('#EXTVLCOPT', '#EXTHTTP', '#KODIPROP', '#EXTVLC')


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


# ---------------- 台标 / EPG 代理归一 ----------------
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


# ---------------- 抓取 ----------------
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


def read_source(source: dict) -> str:
    """取回源文本。url / path 两个字段都接受，填的是网址就走网络，避免填错字段。"""
    target = (source.get('url') or source.get('path') or '').strip()
    if not target:
        raise RuntimeError('源缺少 url 或 path')
    if target.lower().startswith(('http://', 'https://')):
        return fetch(target)
    path = Path(target)
    if not path.exists():
        raise RuntimeError('本地文件不存在：%s' % target)
    return path.read_text(encoding='utf-8-sig', errors='replace')


# ---------------- 解析 ----------------
def parse_m3u(text: str):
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
            if name and line.startswith(EXTRA_PREFIX):
                extra.append(line)
            continue
        if not meta:
            continue
        yield meta, name, extra, line
        meta, name, extra = '', '', []


def parse_txt(text: str):
    """解析 #genre# 分段、以 # 分隔多地址的 txt 源。"""
    group = ''
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if ',' not in line:
            continue
        name, urls = line.split(',', 1)
        name = name.strip()
        if urls.strip().lower() == '#genre#':
            group = name
            continue
        for url in urls.split('#'):
            url = url.split('$', 1)[0].strip()
            if url:
                yield '#EXTINF:-1 group-title="%s"' % group if group else '#EXTINF:-1', name, [], url


def parse(text: str):
    head = text.lstrip('\ufeff')[:4096]
    return parse_m3u(text) if '#EXTM3U' in head else parse_txt(text)


def group_of(meta: str, name: str = '') -> str:
    """分类以台名为准做一次纠偏：xx卫视归卫视，央视频并回央视。"""
    match = GROUP_RE.search(meta)
    group = (match.group(1) if match else '').strip()
    if name.endswith('卫视'):
        return '卫视'
    if group in ('央视', '央视频'):
        return '央视'
    return group or '其他'


def name_key(name: str) -> str:
    """同一频道的归并键：忽略空白与大小写，其余保持原样。"""
    return re.sub(r'\s+', '', name).casefold()


# ---------------- 台名归一 ----------------
# 词表与清洗规则在 scripts/tvnaming.py，alive 与每日主列表共用一套
JUNK_NAME_WORDS = ('口令', '官网', '加群', '微信', '公众号', '二维码', '扫码',
                   '客服', '关注', '订阅', '@', 'http', 'www.', '点击')
JUNK_EMOJI = re.compile('[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]')


def clean_name(raw: str) -> str:
    """台名清洗：机械归一 + 推广名剔除；清洗后为空即视为无效条目。"""
    name = normalize_name(raw)
    if not name or JUNK_EMOJI.search(name):
        return ''
    lowered = name.lower()
    for word in JUNK_NAME_WORDS:
        if word in lowered:
            return ''
    return name


# ---------------- 组装 ----------------
def collect(sources: list[dict], aliases: dict | None = None, verbose: bool = True):
    """抓取并清洗所有源，返回 (频道条目列表, 每个源的统计)。"""
    channels = {}      # key -> {'name', 'group', 'routes': [(meta, extra, url)]}
    url_owner = {}     # url -> name_key，防同一路流被标成两个频道
    aliases = aliases or {}
    stats = []

    for source in sources:
        label = source.get('name') or source.get('url') or source.get('path') or 'unnamed'
        stat = {'source': label, 'total': 0, 'added': 0, 'dup': 0,
                'promo': 0, 'bad_url': 0, 'empty_name': 0, 'junk': 0, 'error': ''}
        try:
            text = read_source(source)
        except Exception as error:  # noqa: BLE001
            stat['error'] = str(error)
            stats.append(stat)
            if verbose:
                print('[alive] 跳过 %s：%s' % (label, error), file=sys.stderr)
            continue

        for meta, name, extra, url in parse(text):
            stat['total'] += 1
            meta = fix_assets(meta)
            if not url.lower().startswith(URL_SCHEMES):
                stat['bad_url'] += 1
                continue
            if is_promo_url(url):
                stat['promo'] += 1
                continue
            if not name:
                stat['empty_name'] += 1
                continue

            cleaned = clean_name(name)
            if not cleaned:
                stat['junk'] += 1
                continue
            cleaned = aliases.get(name_key(cleaned), cleaned)

            ident = name_key(cleaned)
            owner = url_owner.get(url)
            if owner is None:
                url_owner[url] = ident
            elif owner != ident:
                stat['dup'] += 1      # 同一路流挂在别的频道名下
                continue

            region, rest = split_region(cleaned)
            item = channels.setdefault(ident, {'name': cleaned,
                                               'region': region,
                                               'rest': rest,
                                               'group': group_of(meta, cleaned),
                                               'routes': [], 'seen': set()})
            if url in item['seen']:
                stat['dup'] += 1
                continue
            item['seen'].add(url)
            # meta 只保留属性段：原来的「,台名」尾巴必须切掉，否则会被播放器当成名字
            attrs = NAME_RE.match(meta)
            meta = attrs.group('head') if attrs else meta
            meta = re.sub(r'\s*group-title="[^"]*"', '', meta).rstrip()
            item['routes'].append((meta, extra, url))
            stat['added'] += 1
        stats.append(stat)

    return channels, stats


def render(channels: dict, max_routes: int = 0):
    """按分类、地域排序，同一频道的多条源拆成「线路N」。"""
    def sort_key(item):
        group = item['group']
        rank = GROUP_ORDER.index(group) if group in GROUP_ORDER else len(GROUP_ORDER)
        if group == '央视':
            return (rank, (-1, -1), '', natural_key(item['name']))
        place = REGION_RANK.get(item['region'], (len(PROVINCES), 9))
        return (rank, place, item['region'], natural_key(item['rest'] or item['name']))

    ordered = sorted(channels.values(), key=sort_key)

    lines = ['#EXTM3U']
    counts = {}
    multi = 0
    for item in ordered:
        routes = item['routes']
        if max_routes > 0:
            routes = routes[:max_routes]
        if len(routes) > 1:
            multi += 1
        display = '%s·%s' % (item['region'], item['rest']) if item['region'] else item['name']
        for index, (meta, extra, url) in enumerate(routes, 1):
            title = display if index == 1 else '%s 线路%d' % (display, index)
            # tvg-name 跟着显示名走，保证播放器里和 EPG 对齐
            meta = re.sub(r'tvg-name="[^"]*"', 'tvg-name="%s"' % title, meta, count=1) \
                if 'tvg-name=' in meta else meta
            lines.append('%s group-title="%s",%s' % (meta, item['group'], title))
            lines.extend(extra)
            lines.append(url)
            counts[item['group']] = counts.get(item['group'], 0) + 1
    return '\n'.join(lines) + '\n', counts, multi


# ---------------- 入口 ----------------
def load_aliases(path) -> dict:
    """可选的台名别名表：{"常见写法": "统一后的台名"}，用于把散落的异名并到同一频道。"""
    if not path:
        return {}
    target = Path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding='utf-8-sig'))
    except Exception as error:  # noqa: BLE001
        print('[alive] 别名表读取失败 %s：%s' % (path, error), file=sys.stderr)
        return {}
    table = data.get('aliases', {}) if isinstance(data, dict) else {}
    return {name_key(k): str(v).strip() for k, v in table.items() if v}


def load_config(path: str):
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    sources = [s for s in data.get('sources', []) if s.get('enabled', True)]
    return data, sources


def source_label(source: dict) -> str:
    return (source.get('name') or source.get('url') or source.get('path') or 'unnamed').strip()


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict) and isinstance(data.get('sources'), dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {'sources': {}}


def save_state(path: Path, stats: list, total: int) -> None:
    # 合并写入：用 --only 只跑部分源时，不要抹掉其他源的历史
    known = dict(load_state(path).get('sources', {}))
    known.update({stat['source']: stat['added'] for stat in stats if not stat['error']})
    data = {'sources': known,
            'expected': sum(known.values()),
            'total': total,
            'updated': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n',
                    encoding='utf-8', newline='\n')


def threshold(sources: list, state: dict, min_ratio: float, floor: int):
    """按源比例算期望值：只统计当前启用、且有历史记录的源。"""
    history = state.get('sources', {})
    expected = sum(int(history.get(source_label(s), 0) or 0) for s in sources)
    if expected > 0:
        return max(1, int(round(expected * min_ratio))), expected
    return floor, 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='从订阅提取直播源，生成 playlists/alive.m3u')
    parser.add_argument('--config', default=DEFAULT_CONFIG, help='源清单（默认 %s）' % DEFAULT_CONFIG)
    parser.add_argument('--url', help='临时单源地址，给了就不读配置文件')
    parser.add_argument('--output', help='输出文件，默认取配置里的 output')
    parser.add_argument('--min-ratio', type=float, help='本次结果不足「历史合计 × 该比例」视为异常')
    parser.add_argument('--min-lines', type=int, help='没有历史记录时的绝对下限')
    parser.add_argument('--max-routes', type=int, help='每个频道最多保留几条线路，0 = 不限')
    parser.add_argument('--only', action='append', default=[],
                        help='只跑名字包含该关键字的源，可重复')
    args = parser.parse_args(argv)

    if args.url:
        config = {}
        sources = [{'name': '临时源', 'url': args.url}]
    else:
        try:
            config, sources = load_config(args.config)
        except Exception as error:  # noqa: BLE001
            print('[alive] 读配置失败 %s：%s' % (args.config, error), file=sys.stderr)
            return 1

    if args.only:
        sources = [s for s in sources
                   if any(tag in (s.get('name') or '') for tag in args.only)]
    if not sources:
        print('[alive] 没有启用的源，保持原文件不动', file=sys.stderr)
        return 1

    output = Path(args.output or config.get('output') or DEFAULT_OUTPUT)
    min_ratio = args.min_ratio if args.min_ratio is not None else float(
        config.get('min_ratio', DEFAULT_MIN_RATIO))
    floor = args.min_lines if args.min_lines is not None else int(
        config.get('min_lines') or DEFAULT_MIN_LINES)
    max_routes = args.max_routes if args.max_routes is not None else int(
        config.get('max_routes_per_channel') or 0)
    state_path = Path(config.get('state') or DEFAULT_STATE)
    aliases = load_aliases(config.get('aliases') or DEFAULT_ALIASES)

    channels, stats = collect(sources, aliases)
    if not channels:
        print('[alive] 所有源都没取到内容，保留原文件 %s' % output, file=sys.stderr)
        return 1

    content, counts, multi = render(channels, max_routes)
    total_routes = sum(counts.values())

    # 按源比例校验：期望值 = 各启用源上次收录条数之和；没有历史时退回绝对下限
    state = load_state(state_path)
    required, expected = threshold(sources, state, min_ratio, floor)
    failed = [s['source'] for s in stats if s['error']]
    short = total_routes < required
    if short and failed:
        # 有源抓取失败 → 判定为链路问题，保留旧文件，不动历史
        if expected:
            reason = '本次 %d 条，不足历史合计 %d × %.0f%% = %d 条' % (
                total_routes, expected, min_ratio * 100, required)
        else:
            reason = '本次 %d 条，低于绝对下限 %d 条' % (total_routes, floor)
        print('[alive] %s，保留原文件 %s' % (reason, output), file=sys.stderr)
        for stat in stats:
            if stat['error']:
                print('[alive]   失败源 %s：%s' % (stat['source'], stat['error']), file=sys.stderr)
        return 1
    if short and total_routes < floor:
        print('[alive] 本次仅 %d 条，低于绝对下限 %d 条，保留原文件 %s'
              % (total_routes, floor, output), file=sys.stderr)
        return 1
    if short:
        # 所有源都抓取成功，只是上游本身变少：照常发布，免得永久卡在旧文件
        print('[alive] 注意：本次 %d 条低于历史合计 %d 的 %.0f%%，但所有源均抓取成功，'
              '按上游实际产出发布' % (total_routes, expected, min_ratio * 100),
              file=sys.stderr)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(content, encoding='utf-8', newline='\n')
    save_state(state_path, stats, total_routes)

    for stat in stats:
        if stat['error']:
            continue
        print('[alive] %-28s 读到 %-5d 收录 %-5d 重复 %-4d 推广 %-4d 无效 %-3d 空名 %-3d 垃圾名 %d'
              % (stat['source'][:28], stat['total'], stat['added'], stat['dup'],
                 stat['promo'], stat['bad_url'], stat['empty_name'], stat['junk']))
    summary = ', '.join('%s %d' % (g, counts[g]) for g in GROUP_ORDER if g in counts)
    if summary:
        print('[alive] 分类：%s' % summary)
    print('[alive] 频道 %d 个（其中 %d 个有多条线路），线路 %d 条 → %s（%d 字节，未做连通性探测）'
          % (len(channels), multi, total_routes, output, output.stat().st_size))
    if failed:
        print('[alive] 有 %d 个源失败，本次结果仍达标（期望 ≥ %d 条）：%s'
              % (len(failed), required, ', '.join(failed)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())