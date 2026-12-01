# -*- coding: utf-8 -*-
"""
從 OpenStreetMap（Overpass API）下載各景點周邊的建築物輪廓，
並以國土地理院高程磚（dem_png）取得每棟建築的地面高度，
輸出成前端可直接讀取的精簡 JSON（data/buildings/<區域>.json）。

‧ 只使用 Python 標準函式庫（不需 pip install）。
‧ Overpass 與地理院磚皆為免費、免金鑰的服務；請勿高頻率重複執行。

用法（在專案根目錄）：
    py -3 tools/fetch_buildings.py            # 下載尚未下載的區域（--force 全部重抓）
    py -3 tools/fetch_buildings.py takayama   # 只下載指定區域
若出現 SSL 憑證錯誤，可設定環境變數 SSL_CERT_FILE 指向 certifi 的 cacert.pem。
"""
import json
import math
import os
import struct
import sys
import time
import urllib.parse
import urllib.request
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "data", "buildings")
UA = {"User-Agent": "osaka-immersive-build/1.0 (static site data build)"}
# Overpass 公共伺服器（主站忙碌時依序改用鏡像站）
OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
DEM_URL = "https://cyberjapandata.gsi.go.jp/xyz/dem_png/{z}/{x}/{y}.png"
DEM_Z = 14  # 地理院 dem_png 最高縮放層級（約 10 m 網格）

# 區域範圍：西、南、東、北（經緯度）
AREAS = {
    "umeda":      (135.4850, 34.6980, 135.5020, 34.7090),  # 梅田藍天大廈・梅田
    "nakanoshima":(135.4920, 34.6880, 135.5150, 34.6985),  # 中之島・大阪天滿宮
    "osakajo":    (135.5190, 34.6800, 135.5320, 34.6920),
    "namba":      (135.4950, 34.6620, 135.5110, 34.6710),  # 道頓堀・黑門市場
    "tennoji":    (135.5000, 34.6400, 135.5200, 34.6560),  # 新世界・阿倍野・四天王寺
    "sumiyoshi":  (135.4880, 34.6080, 135.4990, 34.6160),
    "tempozan":   (135.4250, 34.6500, 135.4350, 34.6590),
    "sakai":      (135.4800, 34.5600, 135.4930, 34.5710),
    "kishiwada":  (135.3650, 34.4550, 135.3750, 34.4630),
    "katsuoji":   (135.4880, 34.8600, 135.4950, 34.8690),
    "kix":        (135.2300, 34.4280, 135.2520, 34.4400),
}


def http_get(url, data=None, retries=4):
    """下載網址內容；遇到暫時性錯誤（429/5xx）時等待後重試。"""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=UA)
            with urllib.request.urlopen(req, timeout=180) as res:
                return res.read()
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            if err.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(15 * (attempt + 1))
                continue
            raise
    return None


# ---------- PNG 解碼（標準函式庫版，僅支援地理院磚使用的 8-bit RGB/RGBA/索引色） ----------
def decode_png(raw):
    """把 PNG 位元組解成 (寬, 高, 每列 RGB tuple 清單)。"""
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是 PNG 檔")
    pos, idat, palette = 8, b"", None
    width = height = color_type = 0
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        body = raw[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, depth, color_type = struct.unpack(">IIBB", body[:10])
            if depth != 8:
                raise ValueError("只支援 8-bit PNG")
        elif ctype == b"PLTE":
            palette = [tuple(body[i:i + 3]) for i in range(0, len(body), 3)]
        elif ctype == b"IDAT":
            idat += body
        elif ctype == b"IEND":
            break
    bpp = {2: 3, 6: 4, 3: 1}[color_type]
    data = zlib.decompress(idat)
    stride = width * bpp
    rows, prev = [], bytearray(stride)
    i = 0
    for _ in range(height):
        ftype = data[i]
        line = bytearray(data[i + 1:i + 1 + stride])
        i += 1 + stride
        # 依 PNG 規格還原每列的濾波
        for x in range(stride):
            a = line[x - bpp] if x >= bpp else 0
            b = prev[x]
            c = prev[x - bpp] if x >= bpp else 0
            if ftype == 1:
                line[x] = (line[x] + a) & 255
            elif ftype == 2:
                line[x] = (line[x] + b) & 255
            elif ftype == 3:
                line[x] = (line[x] + ((a + b) >> 1)) & 255
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[x] = (line[x] + pr) & 255
        prev = line
        if color_type == 3:
            rows.append([palette[v] for v in line])
        else:
            rows.append([tuple(line[k:k + 3]) for k in range(0, stride, bpp)])
    return width, height, rows


_dem_cache = {}


def dem_tile(x, y):
    """取得（並快取）一張 z14 高程磚，回傳 256×256 的高度陣列（公尺，無資料為 None）。"""
    key = (x, y)
    if key not in _dem_cache:
        raw = http_get(DEM_URL.format(z=DEM_Z, x=x, y=y))
        heights = None
        if raw:
            _, _, rows = decode_png(raw)
            heights = []
            for row in rows:
                out = []
                for r, g, b in row:
                    v = (r << 16) + (g << 8) + b
                    if v == 1 << 23:
                        out.append(None)          # 無資料（海面等）
                    elif v < 1 << 23:
                        out.append(v * 0.01)
                    else:
                        out.append((v - (1 << 24)) * 0.01)
                heights.append(out)
        _dem_cache[key] = heights
    return _dem_cache[key]


def elevation(lon, lat):
    """以 z14 高程磚取得某點的標高（公尺）。"""
    n = 2 ** DEM_Z
    fx = (lon + 180.0) / 360.0 * n
    lat_r = math.radians(lat)
    fy = (1 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n
    tx, ty = int(fx), int(fy)
    tile = dem_tile(tx, ty)
    if not tile:
        return 0.0
    px = min(255, int((fx - tx) * 256))
    py = min(255, int((fy - ty) * 256))
    v = tile[py][px]
    return v if v is not None else 0.0


# ---------- 建築高度推估 ----------
def building_height(tags):
    """依 OSM 標籤推估建築高度（公尺）。"""
    for key in ("height", "building:height"):
        if key in tags:
            try:
                return max(2.5, min(400.0, float(tags[key].replace("m", "").strip())))
            except ValueError:
                pass
    if "building:levels" in tags:
        try:
            return max(1, float(tags["building:levels"])) * 3.2 + 1.0
        except ValueError:
            pass
    kind = tags.get("building", "yes")
    if kind in ("shed", "garage", "garages", "roof", "hut", "carport"):
        return 3.0
    if kind in ("temple", "shrine", "church"):
        return 9.0
    if kind in ("apartments", "commercial", "hotel", "office", "retail", "hospital", "school"):
        return 12.0
    return 6.5  # 日本一般兩層木造住宅


def kind_of(tags):
    """把建築分成前端配色用的幾種類別。"""
    kind = tags.get("building", "yes")
    roof = tags.get("roof:material", "")
    if roof in ("thatch", "grass") or tags.get("building:architecture") == "gassho-zukuri":
        return "thatch"
    if kind in ("temple", "shrine") or "amenity" in tags and tags["amenity"] == "place_of_worship":
        return "temple"
    if tags.get("historic") or kind == "castle":
        return "historic"
    if kind in ("apartments", "commercial", "hotel", "office", "retail", "hospital", "school"):
        return "large"
    return "house"


def fetch_area(name, bbox):
    """下載單一區域並寫出 JSON。"""
    w, s, e, n = bbox
    query = f"""
[out:json][timeout:120];
way["building"]({s},{w},{n},{e});
out body geom;
"""
    body = urllib.parse.urlencode({"data": query}).encode()
    raw, last_err = None, None
    for server in OVERPASS_SERVERS:
        try:
            raw = http_get(server, data=body, retries=2)
            if raw:
                break
        except Exception as err:  # 換下一個伺服器
            last_err = err
    if not raw:
        raise RuntimeError(f"Overpass 下載失敗：{last_err}")
    ways = json.loads(raw)["elements"]
    items = []
    for way in ways:
        geom = way.get("geometry") or []
        if len(geom) < 4:
            continue
        coords = []
        for pt in geom[:-1]:  # 最後一點與第一點相同，省略
            coords += [round(pt["lon"], 6), round(pt["lat"], 6)]
        clon = sum(coords[0::2]) / (len(coords) / 2)
        clat = sum(coords[1::2]) / (len(coords) / 2)
        tags = way.get("tags", {})
        items.append({
            "h": round(building_height(tags), 1),
            "b": round(elevation(clon, clat), 1),
            "k": kind_of(tags),
            "c": coords,
        })
    out = {"area": name, "bbox": list(bbox), "count": len(items),
           "source": "© OpenStreetMap contributors (ODbL)；標高：国土地理院 dem_png",
           "fetched": time.strftime("%Y-%m-%d"), "buildings": items}
    path = os.path.join(OUT_DIR, f"{name}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"{name}: {len(items)} 棟 → {os.path.relpath(path, ROOT)}")


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv  # 加 --force 才會重新下載已存在的區域
    names = args or list(AREAS)
    for name in names:
        if name not in AREAS:
            print("未知區域：", name)
            continue
        if not force and not args and os.path.exists(os.path.join(OUT_DIR, f"{name}.json")):
            print(f"{name}: 已存在，略過（加 --force 重新下載）")
            continue
        try:
            fetch_area(name, AREAS[name])
        except Exception as err:
            print(f"{name}: 失敗 → {err}")
        sys.stdout.flush()
        time.sleep(5)  # 對 Overpass 公共伺服器保持禮貌
    # 寫出索引檔，前端依此判斷何時載入哪個區域
    index = []
    for name, bbox in AREAS.items():
        path = os.path.join(OUT_DIR, f"{name}.json")
        if os.path.exists(path):
            index.append({"id": name, "bbox": list(bbox), "file": f"data/buildings/{name}.json"})
    with open(os.path.join(OUT_DIR, "index.json"), "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
