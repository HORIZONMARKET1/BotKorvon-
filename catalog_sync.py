"""
catalog_sync.py — публикация каталога KORVON.SHOP из Firestore в GitHub Pages (+ резервная копия на Яндекс.Диск).

Подключение к боту: в bot.py, в start_background(), вызывается catalog_sync.start(db).

Настройки (переменные окружения bothost.ru ИЛИ файл catalog_config.json рядом с bot.py):
    FIREBASE_CREDENTIALS_JSON  — уже есть у бота
    GH_TOKEN      — GitHub Personal Access Token (fine-grained, права Contents: Read and write на репозиторий сайта)
    GH_REPO       — например  MyName/Korvon.shop
    GH_BRANCH     — ветка GitHub Pages (по умолчанию main)
    YA_TOKEN      — (необязательно) OAuth-токен Яндекс.Диска для резервной копии
    YA_DIR        — (необязательно) папка на Диске, по умолчанию /korvon-backup
    LITE_EVERY_MIN — как часто обновлять цены/остатки всех товаров (по умолчанию 60 мин)

Как это экономит лимиты Firestore:
  * клиенты больше не читают товары из Firestore — они берут catalog/catalog.json с GitHub Pages;
  * бот слушает ОДИН документ settings/catalogDirty (1 чтение на изменение);
  * изменённые товары (их id пишет сайт при сохранении админом) читаются целиком только по списку id;
  * раз в LITE_EVERY_MIN минут бот читает все товары БЕЗ фото (цены, остатки, счётчики).
"""
import os, json, re, time, base64, hashlib, threading, logging, html
import requests

log = logging.getLogger("catalog_sync")

# Настройки: переменные окружения ИЛИ файл catalog_config.json рядом с bot.py
_FILE = {}
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog_config.json"), encoding="utf-8") as _f:
        _FILE = json.load(_f)
except Exception:
    pass

def _c(name, default=""):
    return str(os.environ.get(name) or _FILE.get(name) or default)

GH_TOKEN  = _c("GH_TOKEN")
GH_REPO   = _c("GH_REPO")
GH_BRANCH = _c("GH_BRANCH", "main")
YA_TOKEN  = _c("YA_TOKEN")
YA_DIR    = _c("YA_DIR", "/korvon-backup").rstrip("/")
LITE_EVERY = int(_c("LITE_EVERY_MIN", "60")) * 60
DEBOUNCE   = 45  # секунд: собираем несколько сохранений в одну публикацию

CATALOG_PATH = "catalog/catalog.json"
IMG_DIR = "catalog/img"

# Поля, которые читаются без фото (то же, что HZ_LITE_FIELDS на сайте)
LITE_FIELDS = ['name','price','oldPrice','optPrice','inStock','stockQty','sellerId','sizes','colors','sizePrices',
 'catalogId','subcatalogId','brand','articul','wholesale','characteristics','viewCount','cartCount','totalSold',
 'soldDays','desc','description','subtitle','promoLabel','priceHistory','createdAt','updatedAt','rating',
 'ratingCount','imgHashes','bundleIds','warrantyMonths','video','videoUrl','weight','tags','active','status',
 'hidden','expiresAt','migratedFrom','deliveryDays','sku','barcode']

# Состояние для команды /catalog (проверка, что всё работает)
STATE = {"started": time.time(), "runs": 0, "fails": 0, "ok_at": 0, "err": "", "err_at": 0, "count": 0,
         "up": 0, "del": 0, "dur": 0.0, "changed_at": 0, "ya": "не настроен", "ya_at": 0,
         "dirty_at": 0, "dirty_events": 0, "img_bytes": 0, "last_ids": 0, "last_full": False}
_notify = None      # функция(text, key=..., every=...) — оповещение админов
_reply = None       # функция(chat, text) — ответ в чат
_force = False
_force_chat = None
_force_full = False
_db = None

_lock = threading.Lock()
_wake = threading.Event()
_dirty_ids = set()
_dirty_all = False
_last_lite = 0.0


# ---------- Firestore -> JSON ----------
def _jsonable(v):
    """Firestore-типы -> JSON. Время -> {seconds, nanoseconds} (сайт превращает обратно в Timestamp)."""
    if hasattr(v, "timestamp") and hasattr(v, "microsecond"):          # datetime / DatetimeWithNanoseconds
        ts = v.timestamp()
        return {"seconds": int(ts), "nanoseconds": int((ts - int(ts)) * 1e9)}
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)


# ---------- GitHub (Git Data API: один коммит на всю публикацию) ----------
def _gh(method, path, **kw):
    r = requests.request(method, "https://api.github.com/repos/%s%s" % (GH_REPO, path),
                         headers={"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/vnd.github+json"},
                         timeout=120, **kw)
    if r.status_code >= 400:
        raise RuntimeError("GitHub %s %s -> %s %s" % (method, path, r.status_code, r.text[:300]))
    return r.json() if r.text else {}


def _gh_read_file(path):
    r = requests.get("https://raw.githubusercontent.com/%s/%s/%s" % (GH_REPO, GH_BRANCH, path),
                     headers={"Authorization": "Bearer " + GH_TOKEN}, timeout=60)
    return r.content if r.status_code == 200 else None


def _gh_list_images():
    """Имена файлов в catalog/img (чтобы удалять ненужные и не загружать повторно)."""
    head = _gh("GET", "/git/ref/heads/" + GH_BRANCH)["object"]["sha"]
    tree = _gh("GET", "/git/trees/%s?recursive=1" % head)
    imgs = [t for t in tree.get("tree", []) if t["path"].startswith(IMG_DIR + "/")]
    STATE["img_bytes"] = sum(int(t.get("size") or 0) for t in imgs)
    return head, {t["path"] for t in imgs}


def _gh_commit(files, delete_paths, message):
    """files: {path: bytes}. Один коммит со всеми изменениями."""
    head, _ = _gh_list_images()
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


# ---------- Яндекс.Диск (резервная копия) ----------
def _ya_put(path, data):
    h = {"Authorization": "OAuth " + YA_TOKEN}
    # создаём папки по пути
    parts = [p for p in path.split("/")[:-1] if p]
    cur = ""
    for p in parts:
        cur += "/" + p
        requests.put("https://cloud-api.yandex.net/v1/disk/resources", headers=h, params={"path": cur}, timeout=30)
    r = requests.get("https://cloud-api.yandex.net/v1/disk/resources/upload", headers=h,
                     params={"path": path, "overwrite": "true"}, timeout=30)
    r.raise_for_status()
    requests.put(r.json()["href"], data=data, timeout=300).raise_for_status()


# ---------- картинки ----------
_DATA_RE = re.compile(r"^data:image/(\w+);base64,(.*)$", re.S)

def _save_images(pid, arr, kind, out_files):
    """Возвращает список URL. data:-картинки превращаются в файлы catalog/img/<id>_<kind><n>_<hash>.<ext>."""
    urls = []
    for i, src in enumerate(arr or []):
        if not isinstance(src, str):
            continue
        m = _DATA_RE.match(src)
        if not m:
            urls.append(src)            # уже обычная ссылка
            continue
        ext = {"jpeg": "jpg"}.get(m.group(1), m.group(1))
        raw = base64.b64decode(m.group(2))
        h = hashlib.sha1(raw).hexdigest()[:10]
        path = "%s/%s_%s%d_%s.%s" % (IMG_DIR, pid, kind, i, h, ext)
        out_files[path] = raw
        urls.append(path)               # относительный путь: сайт и картинки на одном домене
    return urls


# ---------- основная публикация ----------
def _publish(db, ids, full_images_for_all=False):
    """ids — товары, у которых надо перечитать фото. Остальным берём фото из прошлого catalog.json."""
    t0 = time.time()
    raw = _gh_read_file(CATALOG_PATH)
    old = {}
    if raw:
        try:
            old = {p["id"]: p for p in json.loads(raw).get("products", [])}
        except Exception:
            old = {}

    # 1) все товары без фото (N чтений, но маленькие)
    snap = list(db.collection("products").select(LITE_FIELDS).stream())
    live_ids = {d.id for d in snap}
    products, new_files = {}, {}

    need_images = set(ids) | {i for i in live_ids if i not in old}
    if full_images_for_all:
        need_images = set(live_ids)

    for d in snap:
        o = _jsonable(d.to_dict() or {})
        o["id"] = d.id
        if d.id in need_images:
            continue
        prev = old.get(d.id, {})
        o["images"], o["thumbs"] = prev.get("images", []), prev.get("thumbs", [])
        products[d.id] = o

    # 2) товары, у которых нужны фото — читаем целиком (по одному документу)
    for pid in need_images:
        if pid not in live_ids:
            continue
        doc = db.collection("products").document(pid).get()
        if not doc.exists:
            continue
        data = doc.to_dict() or {}
        o = {k: _jsonable(data[k]) for k in LITE_FIELDS if k in data}
        o["id"] = pid
        imgs = _save_images(pid, data.get("images"), "i", new_files)
        thumbs = _save_images(pid, data.get("thumbs"), "t", new_files) or imgs
        o["images"], o["thumbs"] = imgs, thumbs
        products[pid] = o

    # 3) что залить / что удалить
    head, existing = _gh_list_images()
    used = {u for p in products.values() for u in (p["images"] + p["thumbs"]) if u.startswith(IMG_DIR + "/")}
    upload = {p: b for p, b in new_files.items() if p not in existing}
    junk = [p for p in existing if p not in used]

    catalog = {"v": 1, "ts": int(time.time() * 1000), "products": list(products.values())}
    cat_bytes = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if raw and raw == cat_bytes and not upload and not junk:
        log.info("catalog: изменений нет")
        STATE.update(count=len(products), up=0, **{"del": 0}, dur=time.time() - t0)
        return {"changed": False, "count": len(products), "up": 0, "del": 0}
    upload[CATALOG_PATH] = cat_bytes
    _gh_commit(upload, junk, "catalog: %d товаров, +%d файлов, -%d файлов" % (len(products), len(upload) - 1, len(junk)))
    log.info("catalog: опубликовано %d товаров (+%d файлов, -%d)", len(products), len(upload) - 1, len(junk))

    STATE.update(count=len(products), up=len(upload) - 1, **{"del": len(junk)}, dur=time.time() - t0,
                 changed_at=time.time())

    # 4) резервная копия на Яндекс.Диск (не критично, ошибки только в лог)
    if YA_TOKEN:
        try:
            _ya_put("%s/catalog.json" % YA_DIR, cat_bytes)
            for p, b in upload.items():
                if p != CATALOG_PATH:
                    _ya_put("%s/%s" % (YA_DIR, p.split("catalog/", 1)[1]), b)
            STATE["ya"], STATE["ya_at"] = "ok", time.time()
        except Exception as e:
            STATE["ya"], STATE["ya_at"] = "ошибка: %s" % str(e)[:150], time.time()
            log.warning("Яндекс.Диск: %s", e)
    return {"changed": True, "count": len(products), "up": len(upload) - 1, "del": len(junk)}


# ---------- цикл ----------
def _on_dirty(snaps, changes, read_time):
    global _dirty_all
    for s in snaps:
        d = s.to_dict() or {}
        if d.get("ts"):
            STATE["dirty_at"] = time.time()
            STATE["dirty_events"] += 1
        with _lock:
            ids = d.get("ids") or []
            if "*" in ids:
                _dirty_all = True
            _dirty_ids.update(i for i in ids if i != "*")
    _wake.set()


def _loop(db):
    global _dirty_all, _last_lite, _force, _force_chat, _force_full
    first = True
    while True:
        woke = _wake.wait(timeout=60)
        if woke:
            if not _force:
                time.sleep(DEBOUNCE)    # ждём, пока админ закончит серию сохранений
            _wake.clear()
        with _lock:
            ids, full = set(_dirty_ids), _dirty_all or _force_full
            _dirty_ids.clear(); _dirty_all = False
            forced, fchat = _force, _force_chat
            _force = False; _force_chat = None; _force_full = False
        # предупреждение, если каталог давно не обновлялся
        try:
            if _notify and STATE["ok_at"] and time.time() - STATE["ok_at"] > max(3 * LITE_EVERY, 7200):
                _notify("Каталог не обновлялся уже %d мин. Проверьте: /catalog" % ((time.time() - STATE["ok_at"]) // 60),
                        key="catalog_stale", every=6 * 3600)
        except Exception:
            pass
        due = first or (time.time() - _last_lite >= LITE_EVERY)
        if not (ids or full or due or forced):
            continue
        try:
            STATE["runs"] += 1
            STATE["last_ids"], STATE["last_full"] = len(ids), full
            res = _publish(db, ids, full_images_for_all=full)
            _last_lite = time.time(); first = False
            STATE["ok_at"], STATE["err"] = time.time(), ""
            if ids or full:   # очищаем флаг на сайте
                db.collection("settings").document("catalogDirty").set({"ids": [], "doneAt": int(time.time() * 1000)})
            if forced and fchat and _reply:
                _reply(fchat, "✅ Каталог опубликован: %d товаров, новых файлов %d, удалено %d, %.0f сек.%s" % (
                    res["count"], res["up"], res["del"], STATE["dur"], "" if res["changed"] else " (изменений не было)"))
        except Exception as e:
            log.exception("catalog sync error: %s", e)
            STATE["fails"] += 1
            STATE["err"], STATE["err_at"] = str(e)[:300], time.time()
            with _lock:
                _dirty_ids.update(ids); _dirty_all = _dirty_all or full
            try:
                if _notify:
                    _notify("Не удалось опубликовать каталог: <code>%s</code>" % html.escape(str(e)[:300]), key="catalog_err", every=1800)
                if forced and fchat and _reply:
                    _reply(fchat, "❌ Не получилось: <code>%s</code>" % html.escape(str(e)[:300]))
            except Exception:
                pass
            time.sleep(120)


def request_sync(chat=None, full=False):
    """Принудительная публикация (команда /catalog sync | full). Результат придёт в чат."""
    global _force, _force_chat, _force_full
    with _lock:
        _force, _force_chat = True, chat
        _force_full = _force_full or full
    _wake.set()


# ---------- отчёт для админа: /catalog ----------
def _ago(ts):
    if not ts:
        return "—"
    d = int(time.time() - ts)
    if d < 90: return "%d сек назад" % d
    if d < 5400: return "%d мин назад" % (d // 60)
    if d < 172800: return "%.1f ч назад" % (d / 3600)
    return "%d дн назад" % (d // 86400)


def _site_url(db):
    u = _c("SITE_URL")
    if not u:
        try:
            u = ((db.collection("settings").document("main").get().to_dict() or {}).get("siteUrl") or "")
        except Exception:
            u = ""
    if u and not u.startswith("http"):
        u = "https://" + u
    if not u and GH_REPO and "/" in GH_REPO:
        o, r = GH_REPO.split("/", 1)
        u = "https://%s.github.io/%s" % (o, r)
    return u.rstrip("/").split("?")[0].split("#")[0]


def report(db):
    """Живая проверка всех новых функций. Возвращает HTML-текст для Telegram."""
    L, bad = [], 0

    def ok(t): L.append("✅ " + t)
    def warn(t):
        nonlocal bad; bad += 1; L.append("⚠️ " + t)
    def fail(t):
        nonlocal bad; bad += 3; L.append("❌ " + t)

    # 1. Бот: поток и слушатель
    th = [t for t in threading.enumerate() if t.name == "catalog-sync"]
    (ok if th else fail)("Служба синхронизации в боте: %s" % ("работает" if th else "НЕ запущена (проверьте GH_TOKEN / GH_REPO)"))
    if not th:
        return "<b>Каталог KORVON.SHOP — проверка</b>\n\n" + "\n".join(L)
    if STATE["err"]:
        fail("Последняя ошибка (%s): <code>%s</code>" % (_ago(STATE["err_at"]), html.escape(STATE["err"])))
    if STATE["ok_at"]:
        stale = time.time() - STATE["ok_at"] > max(3 * LITE_EVERY, 7200)
        (warn if stale else ok)("Последняя успешная публикация: %s (запусков %d, ошибок %d)" % (_ago(STATE["ok_at"]), STATE["runs"], STATE["fails"]))
    else:
        warn("Публикаций с момента запуска бота ещё не было (бот запущен %s)" % _ago(STATE["started"]))

    # 2. Сайт отмечает изменения товаров
    try:
        d = db.collection("settings").document("catalogDirty").get().to_dict() or {}
        pend = [i for i in (d.get("ids") or [])]
        if pend:
            warn("Ждут публикации товаров: %d (подождите ~1 мин)" % len(pend))
        else:
            ok("Очередь изменений пуста (сохранения от сайта учтены: %d с запуска бота)" % STATE["dirty_events"])
    except Exception as e:
        warn("Не прочитан settings/catalogDirty: %s" % html.escape(str(e)[:120]))

    # 3. GitHub: токен и права
    try:
        r = requests.get("https://api.github.com/repos/" + GH_REPO, headers={"Authorization": "Bearer " + GH_TOKEN,
                         "Accept": "application/vnd.github+json"}, timeout=30)
        if r.status_code == 200:
            perm = (r.json().get("permissions") or {})
            (ok if perm.get("push") else fail)("GitHub: репозиторий %s доступен, запись %s" % (GH_REPO, "разрешена" if perm.get("push") else "ЗАПРЕЩЕНА — нужен Contents: Read and write"))
        elif r.status_code in (401, 403):
            fail("GitHub: токен не принят (%d). Возможно, истёк срок — создайте новый" % r.status_code)
        else:
            fail("GitHub: репозиторий %s не найден (%d)" % (GH_REPO, r.status_code))
    except Exception as e:
        fail("GitHub недоступен: %s" % html.escape(str(e)[:120]))

    # 4. catalog.json в репозитории
    n_repo = None
    try:
        raw = _gh_read_file(CATALOG_PATH)
        if raw:
            j = json.loads(raw); n_repo = len(j.get("products", []))
            age = (time.time() * 1000 - j.get("ts", 0)) / 1000
            ok("catalog.json в репозитории: %d товаров, %d КБ, собран %s" % (n_repo, len(raw) // 1024, _ago(j.get("ts", 0) / 1000)))
        else:
            fail("catalog.json в репозитории не найден (первая публикация ещё не прошла?)")
    except Exception as e:
        fail("catalog.json в репозитории не читается: %s" % html.escape(str(e)[:120]))

    # 5. Сайт: отдаёт каталог и новая версия загружена
    base = _site_url(db)
    if base:
        try:
            t0 = time.time()
            r = requests.get(base + "/catalog/catalog.json", timeout=30, headers={"Cache-Control": "no-cache"})
            ms = int((time.time() - t0) * 1000)
            if r.status_code == 200:
                j = r.json(); n_site = len(j.get("products", []))
                if n_repo is not None and n_site != n_repo:
                    warn("Сайт отдаёт каталог (%d товаров), в репозитории %d — GitHub Pages ещё обновляется (до 1–2 мин)" % (n_site, n_repo))
                else:
                    ok("Клиенты получают каталог с сайта: %d товаров, %d мс" % (n_site, ms))
                # пример картинки
                img = next((u for p in j.get("products", []) for u in (p.get("thumbs") or p.get("images") or []) if u), None)
                if img:
                    iu = img if img.startswith("http") else base + "/" + img.lstrip("/")
                    ri = requests.head(iu, timeout=30, allow_redirects=True)
                    (ok if ri.status_code == 200 else fail)("Фото товара открывается с сайта (%s)" % ("200" if ri.status_code == 200 else "код %d" % ri.status_code))
            else:
                fail("Сайт не отдаёт %s/catalog/catalog.json (код %d)" % (base, r.status_code))
        except Exception as e:
            fail("Сайт %s недоступен: %s" % (base, html.escape(str(e)[:120])))
        try:
            h = requests.get(base + "/", timeout=30).text
            (ok if "hzCatalogFetch" in h else fail)("Новая версия index.html на сайте: %s" % ("загружена" if "hzCatalogFetch" in h else "НЕ найдена — загрузите новый index.html в репозиторий сайта"))
            sw = requests.get(base + "/firebase-messaging-sw.js", timeout=30).text
            (ok if "catalog/catalog.json" in sw else warn)("Service worker: %s" % ("новая версия" if "catalog/catalog.json" in sw else "старая версия — клиенты могут видеть устаревший каталог"))
        except Exception as e:
            warn("Не удалось проверить файлы сайта: %s" % html.escape(str(e)[:120]))
    else:
        warn("Адрес сайта неизвестен — добавьте SITE_URL в настройки бота")

    # 6. Размер фото в репозитории
    mb = STATE["img_bytes"] / 1048576
    if mb:
        (warn if mb > 700 else ok)("Фото в репозитории: %.0f МБ из ~1000 МБ допустимых для GitHub Pages%s" % (mb, " — места мало!" if mb > 700 else ""))

    # 7. Яндекс.Диск
    if YA_TOKEN:
        try:
            r = requests.get("https://cloud-api.yandex.net/v1/disk", headers={"Authorization": "OAuth " + YA_TOKEN}, timeout=30)
            if r.status_code == 200:
                ok("Яндекс.Диск: подключён; последняя копия: %s" % (_ago(STATE["ya_at"]) if STATE["ya"] == "ok" else html.escape(STATE["ya"])))
            else:
                warn("Яндекс.Диск: токен не принят (%d)" % r.status_code)
        except Exception as e:
            warn("Яндекс.Диск недоступен: %s" % html.escape(str(e)[:120]))
    else:
        L.append("➖ Яндекс.Диск (резервная копия): не настроен")

    head = "✅ <b>Всё работает</b>" if bad == 0 else ("⚠️ <b>Работает, есть замечания</b>" if bad < 3 else "❌ <b>Есть проблемы</b>")
    tail = "\n\nКоманды: /catalog sync — опубликовать сейчас, /catalog full — пересобрать всё с фото"
    return "<b>Каталог KORVON.SHOP — проверка</b>\n%s\n\n%s%s" % (head, "\n".join(L), tail)


def start(db=None, notify=None, reply=None):
    global _notify, _reply, _db
    _notify, _reply = notify, reply
    if not (GH_TOKEN and GH_REPO):
        log.warning("catalog_sync: не заданы GH_TOKEN / GH_REPO — отключено")
        return
    if db is None:
        import firebase_admin
        from firebase_admin import credentials, firestore
        if not firebase_admin._apps:
            firebase_admin.initialize_app(credentials.Certificate(json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"])))
        db = firestore.client()
    db.collection("settings").document("catalogDirty").on_snapshot(_on_dirty)
    threading.Thread(target=_loop, args=(db,), daemon=True, name="catalog-sync").start()
    log.info("catalog_sync запущен")
