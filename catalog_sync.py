"""
catalog_sync.py — ХРАНИЛИЩЕ ТОВАРОВ KORVON.SHOP НА GITHUB.

Товары, каталоги и подкаталоги живут ТОЛЬКО в GitHub: файл catalog/catalog.json (схема v2) и фото в catalog/img/.
Firebase для них не используется — клиенты берут всё из catalog.json (GitHub Pages), чтения Firestore почти нулевые.
Единственный, кто меняет catalog.json, — бот (этот модуль). Бот держит копию в памяти и коммитит изменения.

Схема catalog.json:
  {"v":2, "ts":мс,
   "catalogs":    [{"id","name","image","createdAt":{"seconds","nanoseconds"},"tgTopicLink"?}],
   "subcatalogs": [{"id","name","catalogId","image","tgTopicLink"?}],
   "products":    [{"id","name","price",...,"images":[пути],"thumbs":[пути]}]}

Что делает модуль:
  * load()                        — прочитать catalog.json из GitHub при старте;
  * put_product / delete_product  — создать/изменить/удалить товар (фото уходят в catalog/img);
  * put_catalog / put_sub и т.д.  — каталоги и подкаталоги;
  * apply_stock(...)              — остатки по заказам (бот ловит новые заказы);
  * pull_stats(db)                — раз в 10 минут переносит счётчики сайта (stats/productCounters, stats/productRatings) в товары;
  * flush()                       — коммит в GitHub: срочные правки через ~45 сек, счётчики/рейтинг — не чаще раза в час.

  * страницы товаров для Google     — на каждый товар бот создаёт p/<id>.html (название, цена, фото, описание, разметка Product)
                                      и sitemap.xml со всеми товарами. Нужна переменная SITE_URL (https://ваш-домен).

Настройки (переменные окружения ИЛИ файл catalog_config.json рядом с bot.py):
    GH_TOKEN   — GitHub fine-grained token, права Contents: Read and write на репозиторий сайта
    GH_REPO    — например  MyName/Korvon.shop
    GH_BRANCH  — ветка GitHub Pages (по умолчанию main)
    SITE_URL   — адрес сайта, например https://korvontj.shop (для страниц товаров и sitemap.xml)
    CURRENCY   — валюта цен для Google (по умолчанию TJS)
"""
import os, json, re, time, base64, threading, logging, html, copy, hashlib
import urllib.parse
import requests

log = logging.getLogger("catalog_sync")

_FILE = {}
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog_config.json"), encoding="utf-8") as _f:
        _FILE = json.load(_f)
except Exception:
    pass


def _c(name, default=""):
    return str(os.environ.get(name) or _FILE.get(name) or default)


GH_TOKEN = _c("GH_TOKEN")
GH_REPO = _c("GH_REPO")
GH_BRANCH = _c("GH_BRANCH", "main")
CATALOG_PATH = "catalog/catalog.json"
IMG_DIR = "catalog/img"
DEBOUNCE = 45          # сек: срочные правки (товар, остаток) собираются в один коммит
SOFT_EVERY = 3600      # сек: счётчики просмотров / рейтинг коммитим не чаще
STATS_EVERY = 600      # сек: как часто читать stats/* из Firestore (2 чтения)
CHUNK = 25             # файлов фото в одном коммите
PAGES_DIR = "p"        # папка страниц товаров для поисковиков
SEO_CHUNK = 80         # страниц в одном коммите
SITEMAP_PATH = "sitemap.xml"
CURRENCY = _c("CURRENCY", "TJS")

# Поля товара, которые попадают в catalog.json (как раньше на сайте)
LITE_FIELDS = ['name', 'price', 'oldPrice', 'optPrice', 'inStock', 'stockQty', 'sellerId', 'sizes', 'colors', 'sizePrices',
               'catalogId', 'subcatalogId', 'brand', 'articul', 'wholesale', 'characteristics', 'viewCount', 'cartCount', 'totalSold',
               'soldDays', 'desc', 'description', 'subtitle', 'promoLabel', 'priceHistory', 'createdAt', 'updatedAt', 'rating',
               'ratingCount', 'imgHashes', 'bundleIds', 'warrantyMonths', 'video', 'videoUrl', 'weight', 'tags', 'active', 'status',
               'hidden', 'expiresAt', 'migratedFrom', 'deliveryDays', 'sku', 'barcode']

STATE = {"started": time.time(), "commits": 0, "fails": 0, "ok_at": 0, "err": "", "err_at": 0, "dur": 0.0,
         "stats_at": 0, "img_bytes": 0, "loaded": False, "last_msg": "", "seo_pages": 0, "seo_at": 0, "seo_err": ""}
_seo_pending = True        # при запуске и по /catalog sync сверяем страницы товаров с GitHub

DATA = {"v": 2, "ts": 0, "catalogs": [], "subcatalogs": [], "products": []}
_P = {}                      # id -> товар (тот же объект, что и в DATA["products"])
_DL = threading.RLock()      # короткая блокировка данных в памяти
COMMIT_LOCK = threading.RLock()   # сетевые операции GitHub — по одной
PUBLISH_LOCK = COMMIT_LOCK        # старое имя
_files = {}                  # path -> bytes: фото, ждущие коммита
_del = set()                 # path: файлы, которые надо удалить
_ver = 0                     # счётчик правок
_hard_at = 0.0               # когда появилась срочная правка (0 = нет)
_soft = False                # есть только «мягкие» правки (счётчики)
_last_commit = 0.0
_notify = None
_reply = None
_db = None
_wake = threading.Event()
_force_chats = []


def ready():
    return bool(GH_TOKEN and GH_REPO)


# ───────────── GitHub ─────────────
def _gh(method, path, **kw):
    r = requests.request(method, "https://api.github.com/repos/%s%s" % (GH_REPO, path),
                         headers={"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/vnd.github+json"}, timeout=120, **kw)
    if r.status_code >= 400:
        raise RuntimeError("GitHub %s %s -> %s %s" % (method, path, r.status_code, r.text[:300]))
    return r.json() if r.text else {}


def read_repo_file(path):
    """Файл из репозитория (байты) через API — без кэша CDN; None, если файла нет."""
    try:
        r = requests.get("https://api.github.com/repos/%s/contents/%s" % (GH_REPO, path), params={"ref": GH_BRANCH},
                         headers={"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/vnd.github.raw+json"}, timeout=90)
        return r.content if r.status_code == 200 else None
    except Exception as e:
        log.warning("read_repo_file %s: %s", path, e)
        return None


def _gh_list_images():
    head = _gh("GET", "/git/ref/heads/" + GH_BRANCH)["object"]["sha"]
    tree = _gh("GET", "/git/trees/%s?recursive=1" % head)
    imgs = [t for t in tree.get("tree", []) if t["path"].startswith(IMG_DIR + "/")]
    STATE["img_bytes"] = sum(int(t.get("size") or 0) for t in imgs)
    return head, {t["path"] for t in imgs}


def _gh_commit(files, delete_paths, message):
    """files: {path: bytes}. Один коммит. Удаляются только реально существующие файлы."""
    head, existing = _gh_list_images()
    delete_paths = [p for p in delete_paths if p in existing]
    base_tree = _gh("GET", "/git/commits/%s" % head)["tree"]["sha"]
    entries = []
    for path, data in files.items():
        blob = _gh("POST", "/git/blobs", json={"content": base64.b64encode(data).decode(), "encoding": "base64"})
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
    for p in delete_paths:
        entries.append({"path": p, "mode": "100644", "type": "blob", "sha": None})
    if not entries:
        return
    tree = _gh("POST", "/git/trees", json={"base_tree": base_tree, "tree": entries})
    commit = _gh("POST", "/git/commits", json={"message": message, "tree": tree["sha"], "parents": [head]})
    _gh("PATCH", "/git/refs/heads/" + GH_BRANCH, json={"sha": commit["sha"]})


# ───────────── загрузка ─────────────
def load():
    """Читает catalog.json из GitHub в память. Нет файла — пустое хранилище."""
    global DATA
    raw = read_repo_file(CATALOG_PATH)
    d = {"v": 2, "ts": 0, "catalogs": [], "subcatalogs": [], "products": []}
    if raw:
        try:
            j = json.loads(raw.decode("utf-8"))
            d["catalogs"] = j.get("catalogs") or []
            d["subcatalogs"] = j.get("subcatalogs") or []
            d["products"] = j.get("products") or []
            d["ts"] = j.get("ts") or 0
        except Exception as e:
            raise RuntimeError("catalog.json повреждён: %s" % e)
    with _DL:
        DATA = d
        _P.clear()
        _P.update({p["id"]: p for p in d["products"] if p.get("id")})
    STATE["loaded"] = True
    log.info("catalog_sync: загружено %d товаров, %d каталогов, %d подкаталогов", len(d["products"]), len(d["catalogs"]), len(d["subcatalogs"]))


# ───────────── отметка правок ─────────────
def _mark(hard=True, now=False):
    global _ver, _hard_at, _soft
    with _DL:
        _ver += 1
        if hard:
            _hard_at = _hard_at or time.time()
        else:
            _soft = True
    if now:
        flush()
    else:
        _wake.set()


def _ts_now():
    t = time.time()
    return {"seconds": int(t), "nanoseconds": int((t - int(t)) * 1e9)}


# ───────────── товары ─────────────
def products():
    with _DL:
        return list(DATA["products"])


def get_product(pid):
    with _DL:
        return _P.get(pid)


def next_id(prefix=""):
    import uuid
    return prefix + uuid.uuid4().hex[:20]


def put_product(p, files=None, drop_paths=None, now=True):
    """Создать/заменить товар. files — {путь: байты} новых фото; drop_paths — файлы, которые больше не нужны."""
    pid = p.get("id")
    if not pid:
        raise ValueError("нет id товара")
    with _DL:
        old = _P.get(pid)
        if old is not None:
            idx = DATA["products"].index(old)
            DATA["products"][idx] = p
        else:
            DATA["products"].append(p)
        _P[pid] = p
        if files:
            _files.update(files)
        for d in drop_paths or []:
            if d.startswith(IMG_DIR + "/"):
                _del.add(d)
                _files.pop(d, None)
    _mark(True, now)
    return p


def delete_product(pid, now=True):
    with _DL:
        p = _P.pop(pid, None)
        if not p:
            return False
        DATA["products"].remove(p)
        for u in (p.get("images") or []) + (p.get("thumbs") or []):
            if isinstance(u, str) and u.startswith(IMG_DIR + "/"):
                _del.add(u)
                _files.pop(u, None)
    _mark(True, now)
    return True


def search_products(q="", seller=None):
    q = (q or "").strip().lower()
    out = []
    for p in products():
        if seller and p.get("sellerId") != seller:
            continue
        if q and q not in str(p.get("name", "")).lower() and q not in str(p.get("articul", "")).lower() and q not in str(p.get("brand", "")).lower():
            continue
        out.append(p)

    def key(p):
        c = p.get("createdAt")
        return (c.get("seconds") if isinstance(c, dict) else 0) or 0
    out.sort(key=key, reverse=True)
    return out


# ───────────── каталоги и подкаталоги ─────────────
def catalogs():
    with _DL:
        return list(DATA["catalogs"])


def subcatalogs(cat_id=None):
    with _DL:
        return [s for s in DATA["subcatalogs"] if not cat_id or s.get("catalogId") == cat_id]


def get_catalog(cid):
    with _DL:
        return next((c for c in DATA["catalogs"] if c.get("id") == cid), None)


def get_sub(sid):
    with _DL:
        return next((s for s in DATA["subcatalogs"] if s.get("id") == sid), None)


def name_of(kind, did):
    x = get_catalog(did) if kind == "catalogs" else get_sub(did)
    return (x or {}).get("name") or ""


def _put_list(key, item, files, drop, now):
    with _DL:
        lst = DATA[key]
        for i, x in enumerate(lst):
            if x.get("id") == item["id"]:
                lst[i] = item
                break
        else:
            lst.append(item)
        if files:
            _files.update(files)
        for d in drop or []:
            if isinstance(d, str) and d.startswith(IMG_DIR + "/"):
                _del.add(d)
                _files.pop(d, None)
    _mark(True, now)


def put_catalog(c, files=None, drop_paths=None, now=True):
    c.setdefault("createdAt", _ts_now())
    _put_list("catalogs", c, files, drop_paths, now)


def put_sub(s, files=None, drop_paths=None, now=True):
    _put_list("subcatalogs", s, files, drop_paths, now)


def delete_catalog(cid):
    """Только пустой каталог. Возвращает текст ошибки или None."""
    with _DL:
        if any(s.get("catalogId") == cid for s in DATA["subcatalogs"]):
            return "в каталоге есть подкаталоги"
        if any(p.get("catalogId") == cid for p in DATA["products"]):
            return "в каталоге есть товары"
        c = get_catalog(cid)
        if not c:
            return "каталог не найден"
        DATA["catalogs"].remove(c)
        if isinstance(c.get("image"), str) and c["image"].startswith(IMG_DIR + "/"):
            _del.add(c["image"])
    _mark(True, False)
    return None


def delete_sub(sid):
    with _DL:
        if any(p.get("subcatalogId") == sid for p in DATA["products"]):
            return "в подкаталоге есть товары"
        s = get_sub(sid)
        if not s:
            return "подкаталог не найден"
        DATA["subcatalogs"].remove(s)
        if isinstance(s.get("image"), str) and s["image"].startswith(IMG_DIR + "/"):
            _del.add(s["image"])
    _mark(True, False)
    return None


def counts():
    with _DL:
        return len(DATA["products"]), len(DATA["catalogs"]), len(DATA["subcatalogs"])


def snapshot_bytes():
    """Текущий catalog.json (для резервной копии перед очисткой)."""
    with _DL:
        return json.dumps(dict(DATA, ts=int(time.time() * 1000)), ensure_ascii=False, indent=1).encode("utf-8")


def clear_all():
    """ПОЛНАЯ очистка каталога в GitHub: catalog.json становится пустым, все фото из catalog/img удаляются.
    Клиентов и заказы магазина не трогает. Возвращает (товаров, каталогов, подкаталогов, фото)."""
    global _hard_at, _soft, _ver
    with COMMIT_LOCK:
        with _DL:
            n = (len(DATA["products"]), len(DATA["catalogs"]), len(DATA["subcatalogs"]))
            DATA["products"].clear(); DATA["catalogs"].clear(); DATA["subcatalogs"].clear()
            _P.clear(); _files.clear(); _del.clear()
            _ver += 1
        empty = json.dumps({"v": 2, "ts": int(time.time() * 1000), "catalogs": [], "subcatalogs": [], "products": []},
                           ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        _, existing = _gh_list_images()
        imgs = sorted(existing)
        step = 150
        chunks = [imgs[i:i + step] for i in range(0, len(imgs), step)]
        # сначала фото кусками (если оборвётся — каталог ещё прежний, но память уже пуста; повтор безопасен), в последнем коммите — пустой catalog.json
        for i, part in enumerate(chunks[:-1]):
            _gh_commit({}, part, "catalog: очистка, фото %d" % len(part))
        _gh_commit({CATALOG_PATH: empty}, chunks[-1] if chunks else [], "catalog: полная очистка")
        _hard_at, _soft = 0.0, False
        STATE.update(commits=STATE["commits"] + 1, ok_at=time.time(), err="", img_bytes=0)
    try:
        with COMMIT_LOCK:
            _seo_sync([])
    except Exception as e:
        log.warning("clear_all: страницы товаров не очищены: %s", e)
    log.warning("catalog_sync: каталог в GitHub полностью очищен (%s товаров, %s фото)", n[0], len(imgs))
    return n + (len(imgs),)


# ───────────── страницы товаров для Google ─────────────
def _site():
    u = _c("SITE_URL").strip().rstrip("/")
    return ("https://" + u) if u and not u.lower().startswith("http") else u


def _abs(site, path):
    path = str(path or "")
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return site + "/" + urllib.parse.quote(path.lstrip("/"), safe="/")


def _txt(v, n=0, tags=True):
    t = str(v or "")
    if tags:
        t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:n].rstrip() if n else t


def _visible(p):
    return bool(p.get("id")) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(p["id"])) and p.get("active") is not False \
        and not p.get("hidden") and p.get("name")


def _price_num(v):
    try:
        x = float(v)
        return x if x > 0 else None
    except Exception:
        return None


def _page(p, site):
    pid = str(p["id"])
    name = _txt(p.get("name"), 120, tags=False)
    url = "%s/%s/%s.html" % (site, PAGES_DIR, pid)
    app = "%s/?product=%s" % (site, urllib.parse.quote(pid))
    desc = _txt(p.get("desc") or p.get("description") or p.get("subtitle"))
    chars = []
    for c in (p.get("characteristics") or []):
        if isinstance(c, dict) and c.get("key") and c.get("value") is not None:
            chars.append((_txt(c["key"], 80), _txt(c["value"], 200)))
    price = _price_num(p.get("price"))
    old = _price_num(p.get("oldPrice"))
    imgs = [_abs(site, x) for x in (p.get("images") or []) if isinstance(x, str) and x and not x.startswith("data:")][:6]
    in_stock = p.get("inStock") is not False and not (p.get("stockQty") is not None and int(p.get("stockQty") or 0) <= 0)
    brand = _txt(p.get("brand"), 60)
    short = desc or ("%s%s" % (name, (" — " + brand) if brand else ""))
    meta_desc = _txt("%s. %s%s" % (name, ("Цена %s %s. " % (("%g" % price), CURRENCY)) if price else "", short), 158)
    title = "%s — купить в Таджикистане | KORVON.SHOP" % (name if len(name) <= 60 else name[:57] + "...")
    ld = {"@context": "https://schema.org", "@type": "Product", "name": name, "url": url}
    if imgs:
        ld["image"] = imgs
    if desc:
        ld["description"] = desc[:500]
    if brand:
        ld["brand"] = {"@type": "Brand", "name": brand}
    if p.get("articul") or p.get("sku"):
        ld["sku"] = _txt(p.get("articul") or p.get("sku"), 60)
    if price:
        ld["offers"] = {"@type": "Offer", "url": url, "priceCurrency": CURRENCY, "price": "%g" % price,
                        "availability": "https://schema.org/InStock" if in_stock else "https://schema.org/OutOfStock",
                        "seller": {"@type": "Organization", "name": "KORVON.SHOP"}}
    ld_s = json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
    e = html.escape
    rows = "".join("<tr><th>%s</th><td>%s</td></tr>" % (e(k), e(v)) for k, v in chars)
    price_html = ""
    if price:
        price_html = '<div class="pr">%s <small>%s</small>%s</div>' % (e("%g" % price), e(CURRENCY),
                                                                        (' <s>%s</s>' % e("%g" % old)) if old and old > price else "")
    return """<!DOCTYPE html>
<html lang="ru"><head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%(title)s</title>
<meta name="description" content="%(mdesc)s">
<link rel="canonical" href="%(url)s">
<meta name="robots" content="index, follow, max-image-preview:large">
<meta property="og:type" content="product">
<meta property="og:site_name" content="KORVON.SHOP">
<meta property="og:title" content="%(title)s">
<meta property="og:description" content="%(mdesc)s">
<meta property="og:url" content="%(url)s">
%(og_img)s<link rel="icon" href="/favicon.ico">
<script type="application/ld+json">%(ld)s</script>
<style>
body{margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#0b0b0b;color:#f3ead2;line-height:1.55}
.w{max-width:720px;margin:0 auto;padding:18px}
a{color:#e8b64a}.top{display:flex;align-items:center;gap:10px;font-weight:800;margin-bottom:14px}
.top img{width:36px;height:36px;border-radius:9px}
h1{font-size:22px;margin:10px 0}.pr{font-size:26px;font-weight:800;color:#e8b64a;margin:8px 0}.pr small{font-size:15px}.pr s{font-size:15px;color:#999;margin-left:6px}
.g{display:flex;gap:8px;overflow-x:auto}.g img{height:260px;border-radius:12px;background:#151515;flex:none;max-width:100%%}
.btn{display:block;text-align:center;background:linear-gradient(135deg,#f5d27a,#c98f1a);color:#1a1200;font-weight:800;padding:14px;border-radius:12px;text-decoration:none;margin:16px 0}
table{border-collapse:collapse;width:100%%}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #2a2a2a;font-size:14px}th{color:#b9ad8a;font-weight:600;width:42%%}
.st{color:%(stc)s;font-weight:700;font-size:14px}
</style></head><body><div class="w">
<div class="top"><img src="/icon-192.png" alt="KORVON.SHOP"><a href="/" style="text-decoration:none;color:inherit">KORVON.SHOP</a></div>
<h1>%(h1)s</h1>
%(gal)s%(price)s<div class="st">%(stt)s</div>
<a class="btn" href="%(app)s">Открыть в магазине и заказать</a>
%(desc)s%(table)s
<p style="margin-top:22px"><a href="/">← Все товары KORVON.SHOP</a></p>
</div></body></html>
""" % {"title": e(title), "mdesc": e(meta_desc), "url": e(url), "app": e(app), "ld": ld_s,
       "og_img": ('<meta property="og:image" content="%s">\n' % e(imgs[0])) if imgs else "",
       "h1": e(name), "stc": "#5ad17b" if in_stock else "#e5484d", "stt": "В наличии" if in_stock else "Нет в наличии",
       "gal": ('<div class="g">%s</div>' % "".join('<img src="%s" alt="%s" loading="lazy">' % (e(x), e(name)) for x in imgs)) if imgs else "",
       "price": price_html,
       "desc": ("<p>%s</p>" % e(desc)) if desc else "",
       "table": ("<h2 style=\"font-size:17px\">Характеристики</h2><table>%s</table>" % rows) if rows else ""}


def _sitemap(site, ids):
    urls = [site + "/"] + ["%s/%s/%s.html" % (site, PAGES_DIR, i) for i in ids]
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join("  <url><loc>%s</loc></url>\n" % html.escape(u) for u in urls) + "</urlset>\n")


def _blob_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _gh_commit_text(files, delete_paths, message):
    """Небольшие текстовые файлы (страницы, sitemap) прямо в дерево, без отдельных запросов на каждый blob."""
    head = _gh("GET", "/git/ref/heads/" + GH_BRANCH)["object"]["sha"]
    base_tree = _gh("GET", "/git/commits/%s" % head)["tree"]["sha"]
    entries = [{"path": p, "mode": "100644", "type": "blob", "content": d.decode("utf-8")} for p, d in files.items()]
    entries += [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in delete_paths]
    if not entries:
        return
    tree = _gh("POST", "/git/trees", json={"base_tree": base_tree, "tree": entries})
    commit = _gh("POST", "/git/commits", json={"message": message, "tree": tree["sha"], "parents": [head]})
    _gh("PATCH", "/git/refs/heads/" + GH_BRANCH, json={"sha": commit["sha"]})


def _seo_sync(prods):
    """Сверяет страницы товаров и sitemap.xml в GitHub с каталогом; коммитит только изменившееся. Возвращает число страниц."""
    site = _site()
    if not site:
        STATE["seo_err"] = "не задан SITE_URL"
        return 0
    want = {}
    for p in prods:
        if _visible(p):
            want["%s/%s.html" % (PAGES_DIR, p["id"])] = _page(p, site).encode("utf-8")
    ids = sorted(k[len(PAGES_DIR) + 1:-5] for k in want)
    want[SITEMAP_PATH] = _sitemap(site, ids).encode("utf-8")
    head = _gh("GET", "/git/ref/heads/" + GH_BRANCH)["object"]["sha"]
    tree = _gh("GET", "/git/trees/%s?recursive=1" % head)
    have = {t["path"]: t["sha"] for t in tree.get("tree", []) if t["path"].startswith(PAGES_DIR + "/") or t["path"] == SITEMAP_PATH}
    changed = [(p, d) for p, d in want.items() if have.get(p) != _blob_sha(d)]
    stale = [p for p in have if p.startswith(PAGES_DIR + "/") and p not in want]
    STATE["seo_pages"], STATE["seo_at"], STATE["seo_err"] = len(ids), time.time(), ""
    if not changed and not stale:
        return len(ids)
    parts = [dict(changed[i:i + SEO_CHUNK]) for i in range(0, len(changed), SEO_CHUNK)] or [{}]
    for k, part in enumerate(parts):
        last = k == len(parts) - 1
        _gh_commit_text(part, stale if last else [], "seo: страницы товаров (%d)" % (len(part) + (len(stale) if last else 0)))
    log.info("catalog_sync: страницы для Google: %d товаров, обновлено %d, удалено %d", len(ids), len(changed), len(stale))
    return len(ids)


def seo_publish():
    """Принудительная сверка страниц товаров (запуск бота, /catalog sync)."""
    try:
        with COMMIT_LOCK:
            with _DL:
                prods = copy.deepcopy(DATA["products"])
            return _seo_sync(prods)
    except Exception as e:
        STATE["seo_err"] = str(e)[:300]
        log.exception("seo_publish")
        return -1


# ───────────── остатки по заказам ─────────────
def apply_stock(pid, qty, day_key=None):
    """qty > 0 — продано (списать), qty < 0 — вернуть (отмена заказа).
    Возвращает (название, остаток_после | None, нехватка) или None, если товара нет."""
    with _DL:
        p = _P.get(pid)
        if not p:
            return None
        short = 0
        if p.get("stockQty") is not None:
            have = int(p.get("stockQty") or 0)
            new = have - qty
            if new < 0:
                short = -new
                new = 0
            p["stockQty"] = new
            p["inStock"] = new > 0
        p["totalSold"] = max(0, int(p.get("totalSold") or 0) + qty)
        if day_key:
            sd = p.setdefault("soldDays", {})
            sd[day_key] = max(0, int(sd.get(day_key) or 0) + qty)
        res = (p.get("name") or pid, p.get("stockQty"), short)
    _mark(True, False)
    return res


# ───────────── счётчики сайта (stats/*) ─────────────
def pull_stats(db):
    """Читает stats/productCounters и stats/productRatings (2 чтения) и обновляет товары в памяти."""
    changed = 0
    try:
        c = (db.collection("stats").document("productCounters").get().to_dict() or {})
        r = (db.collection("stats").document("productRatings").get().to_dict() or {})
    except Exception as e:
        log.warning("pull_stats: %s", e)
        return 0
    views, carts, rates = c.get("views") or {}, c.get("carts") or {}, r.get("r") or {}
    with _DL:
        for pid, p in _P.items():
            if pid in views and int(views[pid]) != int(p.get("viewCount") or 0):
                p["viewCount"] = int(views[pid]); changed += 1
            if pid in carts and int(carts[pid]) != int(p.get("cartCount") or 0):
                p["cartCount"] = int(carts[pid]); changed += 1
            rv = rates.get(pid)
            if isinstance(rv, dict) and rv.get("count") is not None:
                if p.get("ratingCount") != rv.get("count") or p.get("rating") != rv.get("avg"):
                    p["rating"], p["ratingCount"] = rv.get("avg"), rv.get("count"); changed += 1
    STATE["stats_at"] = time.time()
    if changed:
        _mark(False, False)
    return changed


# ───────────── коммит ─────────────
def flush(images_only=False):
    """Коммит накопленных правок в GitHub. images_only — залить только ждущие фото (без catalog.json). Возвращает True, если что-то ушло."""
    global _hard_at, _soft, _last_commit
    with COMMIT_LOCK:
        with _DL:
            ver0 = _ver
            files = dict(_files)
            dels = set(_del)
            need_cat = (_hard_at or _soft) and not images_only
            if not (files or dels or need_cat):
                return False
            cat_bytes = json.dumps(dict(DATA, ts=int(time.time() * 1000)), ensure_ascii=False, separators=(",", ":")).encode("utf-8") if need_cat else None
            n_prod = len(DATA["products"])
            seo_prods = copy.deepcopy(DATA["products"]) if need_cat else None
        t0 = time.time()
        try:
            items = list(files.items())
            parts = [dict(items[i:i + CHUNK]) for i in range(0, len(items), CHUNK)]
            for k, part in enumerate(parts):
                last = (k == len(parts) - 1)
                extra = {}
                if last and cat_bytes:
                    extra[CATALOG_PATH] = cat_bytes
                _gh_commit(dict(part, **extra), dels if last else [], "catalog: +%d фото%s" % (len(part), ", %d товаров" % n_prod if extra else ""))
            if not parts:
                if cat_bytes or dels:
                    _gh_commit({CATALOG_PATH: cat_bytes} if cat_bytes else {}, dels, "catalog: %d товаров" % n_prod)
        except Exception as e:
            STATE["fails"] += 1
            STATE["err"], STATE["err_at"] = str(e)[:300], time.time()
            log.exception("catalog flush")
            raise
        with _DL:
            for p in files:
                if _files.get(p) == files[p]:
                    _files.pop(p, None)
            for p in dels:
                _del.discard(p)
            if cat_bytes and _ver == ver0:
                _hard_at, _soft = 0.0, False
            elif cat_bytes:
                _hard_at = time.time()   # пока коммитили, пришли новые правки
        STATE.update(commits=STATE["commits"] + 1, ok_at=time.time(), err="", dur=time.time() - t0)
        if cat_bytes:
            _last_commit = time.time()
            try:
                _seo_sync(seo_prods)       # страницы товаров для Google: только изменившиеся
            except Exception as e:
                STATE["seo_err"] = str(e)[:300]
                log.warning("seo sync: %s", e)
        return True


# ───────────── фоновый цикл ─────────────
def _loop():
    global _seo_pending
    last_stats = 0.0
    while True:
        _wake.wait(timeout=30)
        _wake.clear()
        chats = []
        try:
            if _seo_pending:
                _seo_pending = False
                seo_publish()
            with _DL:
                chats, _force_chats[:] = list(_force_chats), []
            if _db is not None and time.time() - last_stats >= STATS_EVERY:
                last_stats = time.time()
                pull_stats(_db)
            with _DL:
                hard_at, soft = _hard_at, _soft
            due_hard = bool(hard_at) and (time.time() - hard_at >= DEBOUNCE)
            due_soft = soft and (time.time() - _last_commit >= SOFT_EVERY)
            if chats or due_hard or due_soft:
                ok = flush()
                for ch in chats:
                    if _reply:
                        _reply(ch, ("✅ Каталог опубликован: %d товаров. Сайт обновится через 1–3 минуты." % len(DATA["products"]))
                               if ok else "✅ Всё уже опубликовано, изменений нет.")
        except Exception as e:
            try:
                if _notify:
                    _notify("Не удалось опубликовать каталог на GitHub: <code>%s</code>" % html.escape(str(e)[:300]), key="catalog_err", every=1800)
                for ch in chats:
                    if _reply:
                        _reply(ch, "❌ Не получилось: <code>%s</code>" % html.escape(str(e)[:300]))
            except Exception:
                pass
            time.sleep(60)


def request_sync(chat=None, full=False):
    """Опубликовать прямо сейчас (команда /catalog sync). Результат придёт в чат."""
    global _seo_pending
    _seo_pending = True
    with _DL:
        if chat:
            _force_chats.append(chat)
    _wake.set()


# ───────────── отчёт админу ─────────────
def _ago(ts):
    if not ts:
        return "—"
    d = int(time.time() - ts)
    if d < 90:
        return "%d сек назад" % d
    if d < 5400:
        return "%d мин назад" % (d // 60)
    if d < 172800:
        return "%.1f ч назад" % (d / 3600)
    return "%d дн назад" % (d // 86400)


def report(db=None):
    L = []
    if not ready():
        return "❌ <b>GitHub не настроен.</b> Задайте переменные GH_TOKEN и GH_REPO."
    with _DL:
        n_p, n_c, n_s = len(DATA["products"]), len(DATA["catalogs"]), len(DATA["subcatalogs"])
        pend = len(_files) + len(_del) + (1 if (_hard_at or _soft) else 0)
    L.append("📦 Товаров: <b>%d</b>, каталогов: %d, подкаталогов: %d" % (n_p, n_c, n_s))
    L.append("🕒 Последняя публикация: %s (коммитов с запуска: %d)" % (_ago(STATE["ok_at"]), STATE["commits"]))
    L.append("⏳ Ждёт публикации: %s" % ("да, изменений: %d" % pend if pend else "нет"))
    L.append("🖼 Фото в GitHub: %.1f МБ" % (STATE["img_bytes"] / 1048576.0))
    L.append("📊 Счётчики сайта прочитаны: %s" % _ago(STATE["stats_at"]))
    if not _site():
        L.append("🔎 Страницы товаров для Google: ⚠️ не задан SITE_URL")
    else:
        L.append("🔎 Страницы товаров для Google: %d (проверено %s)%s" % (
            STATE["seo_pages"], _ago(STATE["seo_at"]), (" ⚠️ <code>%s</code>" % html.escape(STATE["seo_err"][:150])) if STATE["seo_err"] else ""))
    if STATE["err"]:
        L.append("⚠️ Последняя ошибка (%s): <code>%s</code>" % (_ago(STATE["err_at"]), html.escape(STATE["err"][:200])))
    else:
        L.append("✅ Ошибок нет")
    try:
        r = requests.get("https://api.github.com/repos/%s" % GH_REPO, headers={"Authorization": "Bearer " + GH_TOKEN}, timeout=30)
        L.append("🔗 Репозиторий %s: %s" % (html.escape(GH_REPO), "доступен ✅" if r.status_code == 200 else "ошибка %s ❌" % r.status_code))
    except Exception as e:
        L.append("🔗 GitHub недоступен: %s" % html.escape(str(e)[:100]))
    return "<b>Каталог KORVON.SHOP — проверка</b>\n" + "\n".join(L) + "\n\nКоманда: /catalog sync — опубликовать сейчас"


def start(db=None, notify=None, reply=None):
    global _notify, _reply, _db
    _notify, _reply, _db = notify, reply, db
    if not ready():
        log.warning("catalog_sync: не заданы GH_TOKEN / GH_REPO — товары сохранять некуда")
        return
    load()
    threading.Thread(target=_loop, daemon=True, name="catalog-store").start()
    log.info("catalog_sync запущен (GitHub-хранилище)")
