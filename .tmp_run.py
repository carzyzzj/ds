# -*- coding: utf-8 -*-
"""
IPTV 源采集 / 合并 / 探测脚本（daily.yml 内嵌 Python 的独立可运行版本）。

行为：
1. 并发抓取 config/sources.json 中启用的上游 m3u / txt；
2. 频道名规范化、同频道同 URL 去重、五类分类；
3. 推广 / 跳转包装源按内置黑名单剔除；
4. （可选）并发探测每条线路连通性，剔除确认死链，可用线路按首包时间排序；
5. 每频道限保留 N 条，输出 playlists/*.m3u 与 reports/latest.json。

在 GitHub Actions 中由 daily.yml 调用；本地可直接运行做调试：
    python iptv_collect.py
"""

import hashlib
import json
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

# ===================== 可调参数 =====================
MAX_LINES_PER_CHANNEL = 8         # 每个频道最多保留几条线路；0 = 不限，靠这个控体积
UPSTREAM_FETCH_CONCURRENCY = 4    # 上游源抓取并发数
UPSTREAM_RETRY = 1                # 上游源抓取失败重试次数
FETCH_USER_AGENT = 'my-tv-sources/4.0'
# ==================================================

CATEGORIES = [('cctv', '央视'), ('local', '地方台'), ('hmt', '港澳台频道'),
              ('international', '国际频道'), ('other', '其他')]

# --- Promo / ad / redirect-wrapper filter ---
# 按可注册域族拦截，子域名任意变化都能覆盖
PROMO_BLOCK_DOMAINS = (
    'jiduo.me',                          # /api.php?n=tttt token 聚合
    '3116598.xyz',                       # 同一套 API 的镜像域名
    'bkpcp.top',                         # /tl/tuiliu.php 推流跳转脚本
    '061899.xyz',                        # /mg/ 镜像网关
    'jdshipin.com',                      # /TVOD/iptv.php 网页聚合站
    'gongdian.top',                      # 同类跳转壳
)
PROMO_BLOCK_PATH_KEYWORDS = (
    '/ku9/js/web.js',                    # 指向网页的 JS 壳
    'tuiliu.php',                        # 推流跳转脚本
    '/tvod/iptv.php',                    # 网页聚合站入口
)
PROMO_BLOCK_QUERY = ('n=tttt',)
# 采集进频道列表的垃圾条目：打赏/求关注文案、纯日期占位
JUNK_NAME = re.compile(
    r'打赏|给点支持|制作不易|永久维护|觉得好用|频道测试|请支持|扫码|关注公众号|加群|'
    r'^\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日$|^\d{1,3}[KkPp]?$|^[A-Za-z]$|'
    r'^[a-z0-9.\-]+\.(?:com|net|org|cn|io|tv|xyz|top)$')
# 上游把剧集 / 节目名当成频道，且挂着几十条线路，逐条点名剔除
JUNK_EXACT = frozenset({
    '人生是道选择题',
})
# 移动/咪咕系特征：广东移动宽带上首包最快，海外机房探测会误判为超时，故单独加权
MOBILE_HINT = re.compile(r'migu|mcdn|gslb|chinamobile|139\.com|tsfile|:9901|:9906', re.I)


def is_promo_url(url, depth=0):
    """识别推广/广告/跳转包装链接：域族 + 路径 + 查询签名 + 假主机名 + 片段递归。"""
    if depth > 3:
        return False
    try:
        u = urllib.parse.urlparse(url)
    except Exception:
        return True
    scheme = (u.scheme or '').lower()
    host = (u.hostname or '').lower()
    if scheme in ('http', 'https'):
        if not host or ('.' not in host and ':' not in host):
            return True                      # http://A/... 这类假主机名
        for block in PROMO_BLOCK_DOMAINS:
            if host == block or host.endswith('.' + block):
                return True
    path = (u.path or '').lower()
    if any(kw in path for kw in PROMO_BLOCK_PATH_KEYWORDS):
        return True
    query = (u.query or '').lower()
    if any(sig in query for sig in PROMO_BLOCK_QUERY):
        return True
    fragment = (u.fragment or '').strip()
    if fragment.lower().startswith(('http://', 'https://')) and is_promo_url(fragment, depth + 1):
        return True
    return False


def is_mobile_line(url):
    """识别移动/咪咕系线路。这类源在移动宽带上最快，但在 GitHub 海外机房常被判超时。"""
    if MOBILE_HINT.search(url):
        return True
    try:
        host = (urllib.parse.urlparse(url).hostname or '')
    except Exception:
        return False
    return bool(re.match(r'^120\.', host))


# CCTV 数字频道后面的“综合/财经…”属于频道全名的一部分，归一化时并入官方简写
CCTV_TAIL_DROP = re.compile(
    r'^(?:综合|財經|财经|综艺|綜藝|中文国际|中文國際|体育赛事|体育|體育|电影|電影|国防军事|國防軍事|'
    r'电视剧|電視劇|纪录|紀錄|科教|戏曲|戲曲|社会与法|社會與法|新闻|新聞|少儿|少兒|音乐|音樂|'
    r'奥林匹克|奧林匹克|农业农村|農業農村|频道|頻道|台)$')


def normalize(name):
    name = unicodedata.normalize('NFKC', name).strip()
    # 上游 txt 的占位标记：东莞FM104音乐广播[0*0] / 厦门音乐广播0*0][0*0]
    name = re.sub(r'\[?0\*0\]?', '', name).strip()
    # 去掉名字开头的 emoji / 装饰符号；保留「【（( 等中文标点，避免破坏「电视伴音」这类前缀
    name = re.sub(r'^[^\w\u4e00-\u9fff「【（(]+', '', name).strip()
    # 分隔符归一：韩国|EBS1 / 韩国-EBS2 / 高尔夫·网球 → 同一频道
    name = re.sub(r'[|｜]', '', name)
    name = re.sub(r'(?<=[\u4e00-\u9fff])[·•](?=[\u4e00-\u9fff])', '', name)
    name = re.sub(r'(?<=[\u4e00-\u9fff])-(?=[A-Za-z0-9\u4e00-\u9fff])', '', name)
    name = re.sub(r'\s*\((?:\d+[pi]|[248]K)\)\s*$', '', name, flags=re.I)
    name = re.sub(r'\s*(?:超高清|超清|高清|FHD|HD|标清|SD)$', '', name, flags=re.I).strip()
    match = re.fullmatch(r'CETV\s*-?\s*(\d+)\s*$', name, re.I)
    if match:
        return 'CETV' + match.group(1)
    # CCTV + 数字：CCTV1综合 / CCTV-4 中文国际 / CCTV5+体育赛事 统一成 CCTV1 / CCTV4 / CCTV5+
    match = re.fullmatch(r'CCTV\s*-?\s*(\d+)\s*(\+|plus)?\s*[-—:：]?\s*(.*)', name, re.I)
    if match:
        plus = '+' if (match.group(2) or '').lower() in ('+', 'plus') else ''
        tail = (match.group(3) or '').strip()
        if tail and re.fullmatch(r'[48]K', tail, re.I):
            return 'CCTV' + match.group(1) + plus + ' ' + tail.upper()   # CCTV16 4K
        if tail and not CCTV_TAIL_DROP.match(tail):
            return 'CCTV' + match.group(1) + plus + tail
        return 'CCTV' + match.group(1) + plus
    # CCTV + 中文：CCTV兵器科技 / CCTV世界地理 去掉前缀，与清单写法对齐
    match = re.fullmatch(r'CCTV\s*[-—:：]?\s*([^\d\s].*)', name, re.I)
    if match:
        name = match.group(1).strip()
    name = re.sub(r'\s*(?:4K|8K|UHD|2160P)$', '', name, flags=re.I).strip() or name
    return {'文化精品': '央视文化精品', '翡翠台': 'TVB翡翠台', '凤凰中文台': '凤凰中文',
            '凤凰资讯台': '凤凰资讯', '凤凰香港台': '凤凰香港'}.get(name, name)


def key(name):
    return re.sub(r'\s+', '', normalize(name)).casefold()


def parse(text):
    lines = text.lstrip('﻿').splitlines()
    if lines and lines[0].strip().startswith('#EXTM3U'):
        pending = None
        for line in lines[1:]:
            line = line.strip()
            if line.startswith('#EXTINF:'):
                pending = line
            elif line and not line.startswith('#'):
                if pending and ',' in pending:
                    meta, name = pending.rsplit(',', 1)
                    match = re.search(r'group-title="([^"]*)"', meta)
                    attrs = re.findall(r'(?:tvg-)?(country|language)="([^"]*)"', meta, re.I)
                    hint = ' '.join([match[1] if match else ''] +
                                    [k.lower() + ':' + v for k, v in attrs])
                    yield name.strip(), line, meta, hint
                pending = None
    else:
        group = ''
        for line in lines:
            if ',' not in line:
                continue
            name, urls = line.split(',', 1)
            if urls.strip().lower() == '#genre#':
                group = name.strip()
                continue
            for url in urls.split('#'):
                yield name.strip(), url.split('$', 1)[0].strip(), '#EXTINF:-1', group


# 分类规则：清单优先，其余按台名特征识别，避免清单外频道全掉进兜底
CCTV_NAME = re.compile(r'^(?:CCTV|CGTN|CETV|CHC|中央电视|央视|中国教育)', re.I)
HMT_NAME = re.compile(
    r'TVB|翡翠|明珠|无线|無線|ViuTV|RTHK|港台|HOY|Now\s*TV|凤凰|鳳凰|澳广视|澳廣視|澳视|澳視|'
    r'香港|澳门|澳門|台湾|台灣|台视|台視|中视|中視|华视|華視|民视|民視|公视|公視|东森|東森|中天|'
    r'TVBS|三立|年代|非凡|纬来|緯來|八大|龙华|龍華|靖天|靖洋|壹电视|壹電視|大爱|大愛|客家|'
    r'亚洲电视|亞洲電視|寰宇|美亚|美亞|Now爆谷|开电视|開電視', re.I)
LOCAL_PREFIX = re.compile(
    r'^(?:北京|上海|天津|重庆|重慶|河北|山西|内蒙古|内蒙|辽宁|遼寧|吉林|黑龙江|黑龍江|江苏|江蘇|浙江|'
    r'安徽|福建|江西|山东|山東|河南|湖北|湖南|广东|廣東|广西|廣西|海南|四川|贵州|貴州|云南|雲南|西藏|'
    r'陕西|陝西|甘肃|甘肅|青海|宁夏|寧夏|新疆|深圳|广州|廣州|杭州|南京|成都|武汉|武漢|西安|沈阳|瀋陽|'
    r'哈尔滨|哈爾濱|长春|長春|济南|濟南|郑州|鄭州|长沙|長沙|合肥|福州|南昌|昆明|贵阳|貴陽|南宁|南寧|'
    r'兰州|蘭州|西宁|西寧|银川|銀川|乌鲁木齐|烏魯木齊|石家庄|石家莊|太原|呼和浩特|大连|大連|青岛|青島|'
    r'宁波|寧波|厦门|廈門|苏州|蘇州|无锡|無錫|温州|溫州|佛山|东莞|東莞|珠海|汕头|汕頭|湛江|韶关|韶關|'
    r'BTV|SMG|ICS|大湾区|大灣區)')
LOCAL_KIND = re.compile(
    r'卫视|衛視|新闻|新聞|综合|綜合|都市|影视|影視|体育|體育|文艺|文藝|科教|财经|財經|生活|公共|'
    r'少儿|少兒|纪实|紀實|法治|民生|国际|國際|频道|頻道|电视|電視|农村|農村|城市|经济|經濟|'
    r'影视剧|休闲|休閒|购物|購物|公共')
INTL_NAME = re.compile(
    r'BBC|CNN|NHK|KBS|MBC|SBS|Arirang|Al Jazeera|France 24|DW|Deutsche|TV5|RAI|RTR|Bloomberg|CNBC|'
    r'Fox|Sky|HBO|Discovery|National Geographic|History|Cartoon|Anime|MTV|NASA|DAZN|Eurosport|beIN|'
    r'Astro|MediaCorp|TRT|Euronews|NewsAsia|ABC|CBS|NBC|PBS|Arte|ZDF|RTL|TVE|Globo|Telemundo|'
    r'Univision|俄罗斯|俄羅斯|韩国|韓國|朝鲜|朝鮮|日本|美国|美國|英国|英國|法国|法國|德国|德國|'
    r'意大利|西班牙|葡萄牙|荷兰|荷蘭|泰国|泰國|越南|印度|阿拉伯|土耳其|以色列|波兰|波蘭|瑞典|挪威|'
    r'丹麦|丹麥|芬兰|芬蘭|瑞士|奥地利|奧地利|比利时|比利時|希腊|希臘|埃及|南非|巴西|墨西哥|阿根廷|'
    r'加拿大|澳大利亚|澳大利亞|新西兰|新西蘭', re.I)


def classify(name, hints, preferred):
    listed = preferred.get(key(name))
    if listed:
        return listed                        # 清单里明确指定的分类优先
    n = name.strip()
    if CCTV_NAME.match(n):
        return 'cctv'
    if HMT_NAME.search(n):
        return 'hmt'
    if LOCAL_PREFIX.match(n) and LOCAL_KIND.search(n):
        return 'local'
    if INTL_NAME.search(n):
        return 'international'
    h = ' '.join(hints)
    if re.search(r'香港|澳门|澳門|台湾|台灣', n + ' ' + h):
        return 'hmt'
    if re.search(r'[一-鿿]', n):
        return 'other'
    if re.search(r'country:(?:CN|HK|MO|TW)(?:$| )?|language:(?:zh|zho|chi|yue|nan|hak)', h, re.I):
        return 'other'
    return 'international'


def fetch_target(source_name, target):
    """抓取单个上游源，带一次重试；返回文本。失败抛异常。"""
    last_err = None
    for _ in range(UPSTREAM_RETRY + 1):
        try:
            if '://' in target:
                request = urllib.request.Request(target, headers={'User-Agent': FETCH_USER_AGENT})
                with urllib.request.urlopen(request, timeout=30) as response:
                    data = response.read(12000001)
            else:
                data = Path(target).read_bytes()
            if len(data) > 12000000:
                raise ValueError('Source exceeds 12MB: ' + target)
            text = data.decode('utf-8-sig')
            if target.endswith(('.m3u', '.m3u8')) and not text.lstrip().startswith('#EXTM3U'):
                raise ValueError('Invalid M3U header: ' + target)
            return text
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise last_err


# 台标 / EPG 统一走可用的 GitHub 代理：ghfast.top 等经常失效，会导致图标全挂
ASSET_PROXY = 'https://gh-proxy.org/'
ASSET_ATTR = re.compile(r'(tvg-logo|tvg-url|x-tvg-url|url-tvg)="([^"]*)"', re.I)
ASSET_PROXIES = ('gh-proxy.org', 'ghfast.top', 'ghproxy.net', 'gh-proxy.com',
                 'mirror.ghproxy.com', 'gh.llkk.cc', 'ghproxy.cc', 'ghps.cc',
                 'ghproxy.homeboyc.cn', 'gh.api.99988866.xyz')
ASSET_GITHUB = ('raw.githubusercontent.com', 'github.com', 'gist.githubusercontent.com',
                'objects.githubusercontent.com', 'codeload.github.com')


def asset_host(url):
    if not url.lower().startswith('http'):
        return ''
    try:
        netloc = url.split('://', 1)[1].split('/', 1)[0].split('?', 1)[0]
    except IndexError:
        return ''
    return netloc.split('@')[-1].split(':')[0].lower()


def fix_asset(url):
    lowered = url.lower()
    for old in ASSET_PROXIES:
        prefix = 'https://' + old + '/'
        if lowered.startswith(prefix):
            inner = url[len(prefix):]
            # 只剥掉代理壳，内层必须是 GitHub 地址，否则保持原样
            if asset_host(inner) in ASSET_GITHUB:
                return ASSET_PROXY + inner
            return url
    if asset_host(url) in ASSET_GITHUB:
        return ASSET_PROXY + url
    return url


def fix_assets(meta):
    return ASSET_ATTR.sub(lambda m: m.group(1) + '="' + fix_asset(m.group(2)) + '"', meta)


def merge(resources, groups):
    preferred = {key(n): g['file'] for g in groups for n in g['channels']}
    canonical = {key(n): n for g in groups for n in g['channels']}
    channels = {}
    url_owner = {}   # 同一路流被错标成两个频道：只认最先出现的那个，其余丢弃
    stats = []
    for label, text, include_all, mobile_only in resources:
        stat = {'source': label, 'scope': 'all' if include_all else 'channel-list',
                'entries': 0, 'added': 0, 'duplicates': 0, 'invalid': 0,
                'filtered': 0, 'promo_blocked': 0, 'mobile_blocked': 0}
        for original, url, meta, group in parse(text):
            meta = fix_assets(meta)   # 台标 / EPG 统一代理，避免失效域名写进列表
            name = normalize(original)
            if (not name or JUNK_NAME.search(name) or name in JUNK_EXACT
                    or not re.fullmatch(r'(?:https?|rtsp|rtmp|udp|rtp)://[^\s]+', url, re.I)):
                stat['invalid'] += 1
                continue
            if is_promo_url(url):
                stat['promo_blocked'] += 1
                continue
            if mobile_only and not is_mobile_line(url):
                stat['mobile_blocked'] += 1
                continue
            stat['entries'] += 1
            ident = key(name)
            if not include_all and ident not in preferred:
                stat['filtered'] += 1
                continue
            # 同一路流被错标成两个频道时只认先到的那个，避免点 CCTV8 播广西卫视
            owner = url_owner.get(url)
            if owner is None:
                url_owner[url] = ident
            elif owner != ident:
                stat['duplicates'] += 1
                continue
            item = channels.setdefault(ident, {'name': canonical.get(ident, name),
                                               'hints': [], 'lines': [], 'seen': set()})
            if group and group not in item['hints']:
                item['hints'].append(group)
            if url in item['seen']:
                stat['duplicates'] += 1
            else:
                item['seen'].add(url)
                meta = re.sub(r'\s+group-title="[^"]*"', '', meta)
                item['lines'].append((meta, url))
                stat['added'] += 1
        if not stat['entries']:
            raise ValueError('No valid entries: ' + label)
        stats.append(stat)
    if not channels:
        raise ValueError('No channels; retain previous playlists')

    rank = {key(n): i for i, n in enumerate(n for g in groups for n in g['channels'])}
    output = {k: [] for k, _ in CATEGORIES}
    for ident, item in channels.items():
        category = classify(item['name'], item['hints'], preferred)
        output[category].append((rank.get(ident, 1000000), ident, item))

    rendered = {}
    counts = {}
    combined = []
    for slug, label in CATEGORIES:
        records = []
        emitted = 0
        for _, ident, item in sorted(output[slug], key=lambda x: (x[0], x[1])):
            if not item['lines']:      # 兜底：不给空频道占位
                continue
            # 不做连通性检测：移动 / 咪咕线路排前面（广东移动宽带首包最快），其余保持上游顺序
            kept = sorted(item['lines'], key=lambda ln: 0 if is_mobile_line(ln[1]) else 1)
            if MAX_LINES_PER_CHANNEL > 0:
                kept = kept[:MAX_LINES_PER_CHANNEL]
            item['kept'] = kept
            if not kept:
                continue
            emitted += 1
            for meta, url in kept:
                records.extend([meta + ' group-title="' + label + '",' + item['name'], url])
        rendered[slug] = '\n'.join(['#EXTM3U'] + records) + '\n'
        combined.extend(records)
        counts[slug] = {'channels': emitted, 'lines': len(records) // 2}
    rendered['all'] = '\n'.join(['#EXTM3U'] + combined) + '\n'
    emitted_total = sum(v['channels'] for v in counts.values())
    return rendered, {'sources': stats, 'total_channels': emitted_total,
                       'new_channels': sum(k not in preferred for k in channels),
                       'total_lines': len(combined) // 2, 'categories': counts}


def main():
    report = {'time': datetime.now(timezone.utc).isoformat(), 'status': 'retained',
              'policy': 'dsj-all-other-sources-channel-list-five-categories-with-promo-filter-no-probe'}
    for d in ['reports', 'playlists']:
        Path(d).mkdir(exist_ok=True)
    try:
        config = json.loads(Path('config/sources.json').read_text(encoding='utf-8'))
        groups = json.loads(Path('config/channel-order.json').read_text(encoding='utf-8'))
        resources = []
        hashes = {}
        fetch_errors = []
        targets = []
        for source in config['sources']:
            if not source.get('enabled', True):
                continue
            ts = source.get('urls') or [source.get('url') or source['path']]
            for t in ts:
                targets.append((source, t))
        with ThreadPoolExecutor(max_workers=UPSTREAM_FETCH_CONCURRENCY) as ex:
            futures = {ex.submit(fetch_target, s['name'], t): (s, t) for s, t in targets}
            for fut in as_completed(futures):
                source, target = futures[fut]
                label = source['name'] + ' / ' + target.rsplit('/', 1)[-1]
                try:
                    text = fut.result()
                    include_all = source.get('scope') == 'all' or source['name'] == 'bang359/dsj'
                    resources.append((label, text, include_all, bool(source.get('mobile_only'))))
                    hashes[target] = hashlib.sha256(text.encode('utf-8')).hexdigest()
                except Exception as e:  # noqa: BLE001
                    fetch_errors.append({'source': label, 'reason': str(e)})
        if fetch_errors:
            raise ValueError('Upstream fetch failed: ' + json.dumps(fetch_errors, ensure_ascii=False))

        rendered, details = merge(resources, groups)
        for slug, text in rendered.items():
            temporary = Path('playlists/' + slug + '.m3u.tmp')
            temporary.write_text(text, encoding='utf-8', newline='\n')
        for slug in rendered:
            os.replace('playlists/' + slug + '.m3u.tmp', 'playlists/' + slug + '.m3u')
        for obsolete in ['satellite', 'kids', 'sports', 'movies']:
            Path('playlists/' + obsolete + '.m3u').unlink(missing_ok=True)
        Path('reports/source-state.json').write_text(
            json.dumps(hashes, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
        Path('config/update-policy.json').write_text(json.dumps({
            'all_channels_sources': ['bang359/dsj'],
            'other_sources_scope': 'config/channel-order.json',
            'preferred_order': 'config/channel-order.json',
            'categories': dict(CATEGORIES),
            'deduplicate': 'normalized channel name + exact URL + single-owner URL',
            'promo_filter': 'PROMO_BLOCK_DOMAINS + PATH_KEYWORDS + QUERY + fake-host + fragment recursion',
            'dead_link_check': 'disabled (no connectivity probe; every parsed line kept)',
            'max_lines_per_channel': MAX_LINES_PER_CHANNEL,
            'line_order': 'mobile/migu first, otherwise upstream order',
            'on_source_failure': 'retain previous complete playlists',
        }, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
        report.update(status='published', **details)
        # README 不再自动生成：内容已清空，避免每日任务写回
    except Exception as error:  # noqa: BLE001
        report['reason'] = str(error)
    Path('reports/latest.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
    Path('reports/outcome.txt').write_text(
        'success' if report['status'] == 'published' else 'failure', encoding='utf-8', newline='\n')
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
