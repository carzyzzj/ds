import urllib.request, re, json
from concurrent.futures import ThreadPoolExecutor

CANDS = {
 "fanmingming/itvlist": "https://raw.githubusercontent.com/fanmingming/live/main/tv/m3u/itvlist.m3u",
 "vbskycn/ipv4": "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u",
 "YanG-1989/Gather": "https://raw.githubusercontent.com/YanG-1989/m3u/main/Gather.m3u",
 "iptv-org/cn": "https://iptv-org.github.io/iptv/countries/cn.m3u",
 "hujingguang/ChinaIPTV": "https://raw.githubusercontent.com/hujingguang/ChinaIPTV/main/ChinaIPTV.m3u8",
 "moexin/iptv": "https://raw.githubusercontent.com/moexin/iptv/main/m3u/cn.m3u",
 "kimwang/iptv": "https://raw.githubusercontent.com/kimwang1978/x/main/iptv.m3u",
 "jundusl/iptv": "https://raw.githubusercontent.com/jundusl/iptv/main/iptv.m3u",
}
PROMO = re.compile(r"jdshipin|061899|gongdian|jiduo\.me|3116598|bkpcp", re.I)

def check(item):
    name, url = item
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as r:
            data = r.read(12000002)
            code = r.status
        text = data.decode("utf-8-sig", "ignore")
        n = len(re.findall(r"^#EXTINF", text, re.M))
        urls = re.findall(r"^https?://\S+", text, re.M)
        promo = len(PROMO.findall(text))
        names = [l.split(",")[-1].strip() for l in text.splitlines() if l.startswith("#EXTINF")][:6]
        return dict(name=name, code=code, kb=round(len(data)/1024), extinf=n, raw_urls=len(urls),
                    promo=promo, sample=" / ".join(names), ok=True)
    except Exception as e:
        return dict(name=name, code=0, error=str(e)[:80], ok=False)

with ThreadPoolExecutor(8) as ex:
    for r in ex.map(check, CANDS.items()):
        if r["ok"]:
            print(f'{r["name"]:<24} HTTP{r["code"]} {r["kb"]:>7}KB  EXTINF={r["extinf"]:<5} 裸URL={r["raw_urls"]:<5} 推广命中={r["promo"]:<4} | {r["sample"][:70]}')
        else:
            print(f'{r["name"]:<24} 失败: {r["error"]}')
