#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""播放列表渲染规则：主列表（daily.yml）与精选列表（alive）共用一份。

解决的是「播放器认不出这是个什么台」的问题：

* 同一频道的所有线路共用同一个 tvg-id / tvg-name（频道规范名），
  播放器按它归组、也能直接对上 EPG；只有显示名带「线路2 / 线路3」，
  人才分得清哪条是备线。
* 只写 tvg-id / tvg-name / tvg-logo / group-title 四个属性。上游塞进来的
  response-time、x-tvg-url、http-user-agent 之类一律丢掉：有的是别的机器
  测出来的假数据，有的会让播放器误判，还会把文件撑大。
* 线路顺序：移动 / 咪咕优先（广东移动宽带首包最快），同类里清晰度高的在前，
  最后保持上游原始顺序，保证每天生成的结果不会无谓抖动。
* 本条规则不涉及任何连通性 / 延迟探测，清晰度只从台名标记里读。
"""

from __future__ import annotations

import re
from collections import Counter

# 移动 / 咪咕系特征：广东移动宽带上首包最快，海外机房探测会误判为超时，故单独加权
MOBILE_HINT = re.compile(r'migu|mcdn|gslb|chinamobile|139\.com|tsfile|:9901|:9906', re.I)

# 清晰度标记：[] 里的 1080、名字尾巴的 4K、CCTV16 4K 都算
_QUALITY_RULES = (
    (re.compile(r'8k|4320', re.I), 9),
    (re.compile(r'4k|2160', re.I), 8),
    (re.compile(r'1440|1080|超高清|超清|uhd', re.I), 6),
    (re.compile(r'\b720|fhd|\bhd\b|高清', re.I), 4),
    (re.compile(r'576', re.I), 2),
    (re.compile(r'480|sd|标清', re.I), 1),
)

# 播放器会当成属性读的字段，其余全部丢弃
KEEP_ATTRS = ('tvg-logo',)

# 台标兜底：国内可直连的 gitee 镜像，只给认得出的频道套，避免一堆 404
LOGO_TEMPLATE = 'https://gitee.com/mytv-android/myTVlogo/raw/main/img/%s.png'
LOGO_KNOWN = re.compile(
    r'^(?:CCTV\d{1,2}|CETV\d|CGTN)$'
    r'|^(?:CHC|凤凰|鳳凰|TVB).{0,6}$'
    r'|^(?:翡翠台|明珠台)$'
    r'|^\S{2,10}(?:卫视|衛視)$')

# 单条线路最多保留几条额外指令行，防止上游塞垃圾
EXTRA_PREFIX = ('#EXTVLCOPT', '#EXTHTTP', '#KODIPROP', '#EXTVLC')
EXTRA_LIMIT = 4

# 上游把同频道的多条线路写成「CCTV1 线路2」这种名字：渲染时会重新编号，
# 所以清洗阶段先把后缀剥掉，否则同一个台会被当成两个频道、tvg-id 也会撞成
# 「CCTV1-线路2」。
LINE_SUFFIX_RE = re.compile(r'\s*线路\s*\d+\s*$')


def strip_line_suffix(name: str) -> str:
    """去掉上游自带的「线路N」后缀（仅限结尾，剥空了就保留原名）。"""
    return LINE_SUFFIX_RE.sub('', name or '').strip() or (name or '').strip()


def quality_rank(*texts) -> int:
    """从台名 / 属性里读出清晰度档位，越高越清晰；读不出返回 0。"""
    joined = ' '.join(t for t in texts if t)
    for pattern, rank in _QUALITY_RULES:
        if pattern.search(joined):
            return rank
    return 0


def is_mobile_line(url: str) -> bool:
    """识别移动 / 咪咕系线路。"""
    if MOBILE_HINT.search(url):
        return True
    try:
        host = url.split('://', 1)[1].split('/', 1)[0].split(':', 1)[0]
    except IndexError:
        return False
    return bool(re.match(r'^120\.', host))


def line_rank(index: int, url: str, *texts):
    """线路排序键：移动线路 → 清晰度 → 上游原始顺序。"""
    return (0 if is_mobile_line(url) else 1, -quality_rank(*texts), index)


def escape(value: str) -> str:
    """属性值里的双引号会让整行解析错位，统一换成单引号。"""
    return str(value).replace('"', "'").replace('\r', ' ').replace('\n', ' ').strip()


def tvg_id(name: str) -> str:
    """稳定的频道 id：空白压成短横线，其余保持原样（CCTV1 / CCTV16-4K / 安徽卫视）。"""
    return re.sub(r'\s+', '-', (name or '').strip())


def pick_logo(metas) -> str:
    """同一频道的多条线路里选最常见的台标，保证一个台只有一个图标。"""
    found = Counter()
    for meta in metas:
        match = re.search(r'tvg-logo="([^"]*)"', meta or '', re.I)
        if match and match.group(1).strip():
            found[match.group(1).strip()] += 1
    return found.most_common(1)[0][0] if found else ''


def logo_for(name: str) -> str:
    """没有台标时按台名猜一个：只给央视 / 卫视 / 凤凰这类认得出的套。"""
    if LOGO_KNOWN.match(name or ''):
        return LOGO_TEMPLATE % name
    return ''


def strip_attrs(meta: str) -> str:
    """把 EXTINF 拆成属性集合，去掉非白名单字段后的干净版本。"""
    head = (meta or '').rsplit(',', 1)[0] if ',' in (meta or '') else (meta or '')
    kept = []
    for key, value in re.findall(r'([\w-]+)="([^"]*)"', head):
        if key.lower() in KEEP_ATTRS:
            kept.append('%s="%s"' % (key, escape(value)))
    return ('#EXTINF:-1 ' + ' '.join(kept)).strip()


def extra_lines(lines) -> list:
    """只放行 VLC / Kodi 的播放指令行（部分源必须带 UA / Referer 才播得动）。"""
    out = []
    for line in lines or []:
        text = (line or '').strip()
        if text.startswith(EXTRA_PREFIX):
            out.append(text)
        if len(out) >= EXTRA_LIMIT:
            break
    return out


def extinf(name: str, group: str, index: int = 1, logo: str = '') -> str:
    """渲染一行 EXTINF：属性统一、线路号只出现在显示名里。"""
    title = name if index <= 1 else '%s 线路%d' % (name, index)
    attrs = ['tvg-id="%s"' % escape(tvg_id(name)),
             'tvg-name="%s"' % escape(name)]
    if logo:
        attrs.append('tvg-logo="%s"' % escape(logo))
    attrs.append('group-title="%s"' % escape(group))
    return '#EXTINF:-1 ' + ' '.join(attrs) + ',' + escape(title)


def channel_count(text: str) -> int:
    """按 tvg-name 数频道；老文件没有 tvg-name 时退回显示名。"""
    names = set()
    for line in text.splitlines():
        if not line.startswith('#EXTINF'):
            continue
        match = re.search(r'tvg-name="([^"]*)"', line, re.I)
        names.add(match.group(1) if match else line.rsplit(',', 1)[-1])
    return len(names)
