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
# 省级行政区顺序，用于分组排序
PROVINCES = (
    '北京', '天津', '河北', '山西', '内蒙古', '辽宁', '吉林', '黑龙江',
    '上海', '江苏', '浙江', '安徽', '福建', '江西', '山东', '河南',
    '湖北', '湖南', '广东', '广西', '海南', '重庆', '四川', '贵州',
    '云南', '西藏', '陕西', '甘肃', '青海', '宁夏', '新疆',
    '香港', '澳门', '台湾',
)
PROVINCE_ALIAS = {'内蒙': '内蒙古', '黑龙江省': '黑龙江'}

CITIES = {
    '广东': ('广州', '深圳', '珠海', '汕头', '佛山', '韶关', '湛江', '肇庆', '江门', '茂名',
             '惠州', '梅州', '汕尾', '河源', '阳江', '清远', '东莞', '中山', '潮州', '揭阳', '云浮'),
    '浙江': ('杭州', '宁波', '温州', '嘉兴', '湖州', '绍兴', '金华', '衢州', '舟山', '台州', '丽水'),
    '江苏': ('南京', '无锡', '徐州', '常州', '苏州', '南通', '连云港', '淮安', '盐城', '扬州',
             '镇江', '泰州', '宿迁'),
    '湖北': ('武汉', '黄石', '十堰', '宜昌', '襄阳', '鄂州', '荆门', '孝感', '荆州', '黄冈',
             '咸宁', '随州', '恩施', '江夏', '麻城', '长阳'),
    '湖南': ('长沙', '株洲', '湘潭', '衡阳', '邵阳', '岳阳', '常德', '张家界', '益阳', '郴州',
             '永州', '怀化', '娄底'),
    '山东': ('济南', '青岛', '淄博', '枣庄', '东营', '烟台', '潍坊', '济宁', '泰安', '威海',
             '日照', '临沂', '德州', '聊城', '滨州', '菏泽'),
    '河南': ('郑州', '开封', '洛阳', '平顶山', '安阳', '鹤壁', '新乡', '焦作', '濮阳', '许昌',
             '漯河', '三门峡', '南阳', '商丘', '信阳', '周口', '驻马店'),
    '安徽': ('合肥', '芜湖', '蚌埠', '淮南', '马鞍山', '淮北', '铜陵', '安庆', '黄山', '滁州',
             '阜阳', '宿州', '六安', '亳州', '池州', '宣城'),
    '福建': ('福州', '厦门', '莆田', '三明', '泉州', '漳州', '南平', '龙岩', '宁德'),
    '江西': ('南昌', '景德镇', '萍乡', '九江', '新余', '鹰潭', '赣州', '吉安', '宜春', '抚州', '上饶'),
    '广西': ('南宁', '柳州', '桂林', '梧州', '北海', '防城港', '钦州', '贵港', '玉林', '百色',
             '贺州', '河池', '来宾', '崇左'),
    '四川': ('成都', '自贡', '攀枝花', '泸州', '德阳', '绵阳', '广元', '遂宁', '内江', '乐山',
             '南充', '眉山', '宜宾', '广安', '达州', '雅安'),
    '陕西': ('西安', '铜川', '宝鸡', '咸阳', '渭南', '延安', '汉中', '榆林', '安康', '商洛'),
    '河北': ('石家庄', '唐山', '秦皇岛', '邯郸', '邢台', '保定', '张家口', '承德', '沧州', '廊坊', '衡水'),
    '山西': ('太原', '大同', '阳泉', '长治', '晋城', '朔州', '晋中', '运城', '忻州', '临汾', '吕梁'),
    '辽宁': ('沈阳', '大连', '鞍山', '抚顺', '本溪', '丹东', '锦州', '营口', '阜新', '辽阳',
             '盘锦', '铁岭', '朝阳', '葫芦岛'),
    '吉林': ('长春', '吉林', '四平', '辽源', '通化', '白山', '松原', '白城', '延边'),
    '黑龙江': ('哈尔滨', '齐齐哈尔', '鸡西', '鹤岗', '双鸭山', '大庆', '伊春', '佳木斯',
               '七台河', '牡丹江', '黑河', '绥化'),
    '内蒙古': ('呼和浩特', '包头', '乌海', '赤峰', '通辽', '鄂尔多斯', '呼伦贝尔', '巴彦淖尔',
               '乌兰察布', '兴安盟', '锡林郭勒', '阿拉善'),
    '新疆': ('乌鲁木齐', '克拉玛依', '吐鲁番', '哈密', '喀什', '伊犁', '阿克苏', '和田',
             '石河子', '奎屯', '可克达拉', '五家渠', '阿拉尔', '图木舒克'),
    '云南': ('昆明', '曲靖', '玉溪', '保山', '昭通', '丽江', '普洱', '临沧', '大理'),
    '贵州': ('贵阳', '六盘水', '遵义', '安顺', '毕节', '铜仁'),
    '西藏': ('拉萨', '日喀则', '昌都', '林芝', '山南', '那曲', '阿里'),
    '甘肃': ('兰州', '天水', '白银', '酒泉', '张掖', '武威', '平凉', '庆阳', '定西', '陇南'),
    '青海': ('西宁', '海东'),
    '宁夏': ('银川', '石嘴山', '吴忠', '固原', '中卫'),
    '海南': ('海口', '三亚', '儋州'),
}

# 地域词表：省份优先，城市次之；长词优先匹配（苏州 先于 江苏）
REGION_RANK = {}
for _index, _province in enumerate(PROVINCES):
    REGION_RANK[_province] = (_index, 0)
    for _city in CITIES.get(_province, ()):
        if _city != _province:
            REGION_RANK.setdefault(_city, (_index, 1))
REGIONS = tuple(sorted(REGION_RANK, key=len, reverse=True))

# 明显是推广 / 无效的台名
JUNK_NAME_WORDS = ('口令', '官网', '加群', '微信', '公众号', '二维码', '扫码',
                   '客服', '关注', '订阅', '@', 'http', 'www.', '点击')
JUNK_EMOJI = re.compile('[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]')
QUALITY_TAG = re.compile(
    r'[\(\[]\s*(?:[1-9]\d{2,3}[piP]|[48]K|HD|FHD|UHD|SD|高清|超高清|蓝光|Not\s*24/?7|24/?7)\s*[\)\]]',
    re.I)
TRAILING_QUALITY = re.compile(r'(?:超高清|高清|蓝光|HD|FHD)$', re.I)
CHANNEL_SET = re.compile(r'(?<=[\u4e00-\u9fa5])\d{1,2}套(?=[\u4e00-\u9fa5])')
NET_MARK = re.compile(r'[「【\[](?:移动|电信|联通|广电|IPTV)[」】\]]', re.I)
# 中文台名后缀统一：新闻台 / 综合台 → 新闻 / 综合（翡翠台、明珠台这类专名不动）
TAI_SUFFIX = re.compile(r'(新闻|综合|财经|影视|文艺|体育|科教|都市|生活|公共|法治|法制|电视剧)台$')
# 央视各套的规范短名，去掉“综合/财经/…”描述，和 CCTVn 对齐
CCTV_ALIAS = re.compile(
    r'^(CCTV\d{1,2}\+?)(中文国际|体育赛事|国防军事|农业农村|社会与法|奥林匹克|电视剧|'
    r'综合|财经|综艺|体育|电影|纪录|少儿|音乐|新闻|科教|戏曲)$')
# 央视风云系付费频道：CCTV世界地理 / CCTV风云剧场 这类前缀两种写法并存，统一去掉 CCTV
CCTV_NAMED = re.compile(r'^CCTV(?=\D)(?=[\u4e00-\u9fa5])')
# 常见异体字 / 旧写法
NAME_FIXES = (('叁', '三'), ('頻道', '频道'), ('臺', '台'))


def clean_name(raw: str) -> str:
    """台名清洗：去推广、去清晰度标记、去冗余后缀，统一写法。清洗后为空视为无效。"""
    name = unicodedata.normalize('NFKC', raw or '').strip()
    name = re.sub(r'\s+', ' ', name)
    if not name:
        return ''
    for old, new in NAME_FIXES:
        name = name.replace(old, new)
    if name.startswith('内蒙') and not name.startswith('内蒙古'):
        name = '内蒙古' + name[2:]
    if JUNK_EMOJI.search(name):
        return ''
    lowered = name.lower()
    for word in JUNK_NAME_WORDS:
        if word in lowered:
            return ''
    for _ in range(2):
        name = QUALITY_TAG.sub('', name).strip()
    name = NET_MARK.sub('', name)
    name = CHANNEL_SET.sub('', name)
    name = TAI_SUFFIX.sub(r'\1', name)
    name = CCTV_ALIAS.sub(r'\1', name)
    name = CCTV_NAMED.sub('', name)
    name = re.sub(r'(?<=[\u4e00-\u9fa5])\s+(?=\d)', '', name)
    name = re.sub(r'[|｜/／]', '·', name)
    name = re.sub(r'\s*·\s*', '·', name)
    name = re.sub(r'^[·\-_,，、]+|[·\-_,，、]+$', '', name).strip()
    if len(name) > 3:
        name = TRAILING_QUALITY.sub('', name).strip()
    if len(name) > 3 and name.endswith('频道'):
        name = name[:-2].strip()
    # 纯中文前缀 + 1~2 位数字：补零，保证播放器里 01 02 … 10 顺序正常
    match = re.fullmatch(r'([\u4e00-\u9fa5·]+?)(\d{1,2})', name)
    if match and not match.group(1).endswith(('CCTV', 'CGTN')):
        name = '%s%02d' % (match.group(1), int(match.group(2)))
    return name


def split_region(name: str):
    """拆成 (地域, 台名)；拆不出来返回 ('', 原名)。"""
    for region in REGIONS:
        if name.startswith(region) and len(name) > len(region):
            rest = name[len(region):].lstrip('·-| ')
            # 广东台经典剧 → 广东·经典剧：台名前的“台/频道”是冗余
            rest = re.sub(r'^(?:台|频道|电视台)', '', rest)
            if not rest or rest == '卫视':
                continue
            return region, rest
    return '', name


def natural_key(text: str):
    """数字按数值排序：CCTV2 排在 CCTV10 前面。"""
    parts = re.split(r'(\d+)', text)
    return [(1, int(p)) if p.isdigit() else (0, p.casefold()) for p in parts if p]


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