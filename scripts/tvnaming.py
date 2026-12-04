#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""台名归一：地域词表、异名清洗、显示格式。

两份产物共用：
* scripts/fetch_alive.py（alive.m3u）
* .github/workflows/daily.yml（内嵌脚本，按 day 抓取主列表）

设计原则：只做可逆的机械清洗（去掉清晰度标记、套号、冗余“频道”、异体字），
不改台名语义；地域拆分靠词表最长匹配，拆不出来就原样返回。
"""

from __future__ import annotations

import re
import unicodedata

# ---------------- 地域 ----------------
PROVINCES = (
    '北京', '天津', '河北', '山西', '内蒙古', '辽宁', '吉林', '黑龙江',
    '上海', '江苏', '浙江', '安徽', '福建', '江西', '山东', '河南',
    '湖北', '湖南', '广东', '广西', '海南', '重庆', '四川', '贵州',
    '云南', '西藏', '陕西', '甘肃', '青海', '宁夏', '新疆',
    '香港', '澳门', '台湾',
)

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

# 地域 -> (省序, 层级)：层级 0 = 省级，1 = 城市
REGION_RANK = {}
for _index, _province in enumerate(PROVINCES):
    REGION_RANK[_province] = (_index, 0)
    for _city in CITIES.get(_province, ()):
        if _city != _province:
            REGION_RANK.setdefault(_city, (_index, 1))
# 长词优先，避免「苏州」被「江苏」以外的短词抢先命中
REGIONS = tuple(sorted(REGION_RANK, key=len, reverse=True))

# ---------------- 清洗 ----------------
# 清晰度 / 画质 / 播放状态标记：(720p) (1080p) [4K] (Not 24/7) 等
QUALITY_TAG = re.compile(
    r'[\(\[]\s*(?:[1-9]\d{2,3}[piP]|[48]K|HD|FHD|UHD|SD|高清|超高清|蓝光|Not\s*24/?7|24/?7)\s*[\)\]]',
    re.I)
TRAILING_QUALITY = re.compile(r'(?:超高清|高清|蓝光|HD|FHD)$', re.I)
# 新疆5套维语影视 → 新疆维语影视
CHANNEL_SET = re.compile(r'(?<=[\u4e00-\u9fa5])\d{1,2}套(?=[\u4e00-\u9fa5])')
# 咪咕直播 10「移动」 → 咪咕直播10
NET_MARK = re.compile(r'[「【\[](?:移动|电信|联通|广电|IPTV)[」】\]]', re.I)
# 新闻台 / 综合台 → 新闻 / 综合；翡翠台、明珠台这类专名不动
TAI_SUFFIX = re.compile(r'(新闻|综合|财经|影视|文艺|体育|科教|都市|生活|公共|法治|法制|电视剧)台$')
# CCTV1综合 / CCTV5+体育赛事 → CCTV1 / CCTV5+
CCTV_ALIAS = re.compile(
    r'^(CCTV\d{1,2}\+?)(中文国际|体育赛事|国防军事|农业农村|社会与法|奥林匹克|电视剧|'
    r'综合|财经|综艺|体育|电影|纪录|少儿|音乐|新闻|科教|戏曲)$')
# CCTV世界地理 / CCTV风云剧场 与 世界地理 / 风云剧场 两种写法并存，统一去掉前缀
CCTV_NAMED = re.compile(r'^CCTV(?=\D)(?=[\u4e00-\u9fa5])')
NAME_FIXES = (('叁', '三'), ('頻道', '频道'), ('臺', '台'))
# 纯中文前缀 + 1~2 位数字补零，保证播放器里 01 02 … 10 顺序正常
TRAILING_NUM = re.compile(r'([\u4e00-\u9fa5·]+?)(\d{1,2})')


def normalize_name(raw: str) -> str:
    """台名机械清洗，不判断是否垃圾（垃圾判定交给调用方，各产物口径不同）。"""
    name = unicodedata.normalize('NFKC', raw or '').strip()
    name = re.sub(r'\s+', ' ', name)
    if not name:
        return ''
    for old, new in NAME_FIXES:
        name = name.replace(old, new)
    if name.startswith('内蒙') and not name.startswith('内蒙古'):
        name = '内蒙古' + name[2:]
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
    match = TRAILING_NUM.fullmatch(name)
    if match and not match.group(1).endswith(('CCTV', 'CGTN')):
        name = '%s%02d' % (match.group(1), int(match.group(2)))
    return name


def split_region(name: str):
    """拆成 (地域, 台名)。拆不出来返回 ('', 原名)。"""
    for region in REGIONS:
        if name.startswith(region) and len(name) > len(region):
            rest = name[len(region):].lstrip('·-| ')
            rest = re.sub(r'^(?:台|频道|电视台)', '', rest)   # 广东台经典剧 → 广东·经典剧
            if not rest or rest == '卫视':                    # 安徽卫视 保持原样
                continue
            return region, rest
    return '', name


def format_display(name: str) -> str:
    """展示名：地域·频道；拆不出地域就原样返回。"""
    region, rest = split_region(name)
    return '%s·%s' % (region, rest) if region else name


def natural_key(text: str):
    """数字按数值排序：CCTV2 排在 CCTV10 前面。"""
    parts = re.split(r'(\d+)', text)
    return [(1, int(p)) if p.isdigit() else (0, p.casefold()) for p in parts if p]
