import urllib.request, re
from concurrent.futures import ThreadPoolExecutor

CANDS = {
 "BurningC4/Chinese-IPTV": "https://raw.githubusercontent.com/BurningC4/Chinese-IPTV/master/TV-IPV4.m3u",
 "Kimentanm/aptv": "https://raw.githubusercontent.com/Kimentanm/aptv/master/m3u/iptv.m3u",
 "joevess/IPTV": "https://raw.githubusercontent.com/joevess/IPTV/main/iptv.m3u",
 "YueChan/Live": "https://raw.githubusercontent.com/YueChan/Live/main/IPTV.m3u",
 "ssili126/tv": "https://raw.githubusercontent.com/ssili126/tv/main/itvlist.txt",
 "fanmingming.cn": "https://live.fanmingming.cn/tv/m3u/itvlist.m3u",
 "zbefine/iptv": "https://raw.githubusercontent.com/zbefine/iptv/main/iptv.m3u",
 "imDazui/cn": "https://raw.githubusercontent.com/imDazui/Tvlist-awesome-m3u-m3u8/master/m3u/%E5%9B%BD%E5%86%85%E7%94%B5%E8%A7%86%E5%8F%B0.m3u",
}
PROMO = re.compile(r"jdshipin|061899|gongdian|jiduo\.me|3116598|bkpcp|ku9/js", re.I)

def check(item):
    name, url = item
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as r:
            data = r.read(12000002); code = r.status
        text = data.decode("utf-8-sig", "ignore")
        n = len(re.findall(r"^#EXTINF", text, re.M))
        raw = len(re.findall(r"^https?://\S+", text, re.M))
        if not n:
            n = len([l for l in text.splitlines() if l.count(",") and not l.startswith("#") and l.split(",",1)[1].strip().lower() != "#genre#"])
        promo = len(PROMO.findall(text))
        names = [l.split(",")[-1].strip() for l in text.splitlines() if l.startswith("#EXTINF")][:6]
        return f'{name:<26} HTTP{code} {round(len(data)/1024):>6}KB  条目≈{n:<5} 推广={promo:<3} | {" / ".join(names)[:66]}'
    except Exception as e:
        return f'{name:<26} 失败: {str(e)[:70]}'

with ThreadPoolExecutor(8) as ex:
    for line in ex.map(check, CANDS.items()):
        print(line)
