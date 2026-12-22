# -*- coding: utf-8 -*-
"""
bot_tools.py — управление магазином через Telegram-бота (админ и продавцы).

Товары, каталоги и подкаталоги хранятся ТОЛЬКО в GitHub (см. catalog_sync.py); Firebase — для клиентов, заказов и т.д.

  /menu                 — главное меню (кнопки)
  📥 Опубликовать данные JSON — импорт резервной копии старого Firebase: клиенты, заказы и прочее → в новый Firebase,
                          товары, каталоги, подкаталоги и фото → в GitHub (только админ)
  🆕 Новая публикация   — создание товара: название → ИИ (OpenRouter) подбирает описание, характеристики, каталог и подкаталог →
                          карточка с кнопками (цена, старая цена, бренд, цвета, наличие, фото…) → «Создать» → GitHub
  📦 Товары / Мои товары — список, поиск, правка, наличие, удаление (продавец видит и правит только свои)
  📁 Каталоги           — создать/переименовать/удалить каталог и подкаталог, фото (только админ)

Роли: админ — по ADMIN_IDS; продавец — пользователь сайта с role=seller и привязанным Telegram (users.telegramChatId).
Переменные: OPENROUTER_API_KEY (+ OPENROUTER_MODEL, по умолчанию openai/gpt-4o-mini).
"""
import base64, gzip, hashlib, io, json, logging, os, re, threading, time, uuid, zipfile
from datetime import datetime, timezone

import requests
from firebase_admin import firestore as _fs

import catalog_sync as cs

log = logging.getLogger("bot_tools")

C = {}            # db, tg, say, esc, admin_ids, token, notify, hooks
NEW = {}          # chat -> сессия (товар / каталог)
PENDING = {}      # token -> файл копии, ждёт подтверждения
LISTQ = {}        # chat -> строка поиска в списке товаров
PANEL = {}        # chat -> id сообщения с меню (одно на чат)
MAX_PHOTOS = 8
DATA_RE = re.compile(r"^data:image/(\w+);base64,(.*)$", re.S)
STORE_COLS = ("products", "catalogs", "subcatalogs")   # живут в GitHub, в Firestore не пишутся
PAGE = 8


def init(db, tg, say, esc, admin_ids, token, notify, hooks=None):
    C.update(db=db, tg=tg, say=say, esc=esc, admin_ids=admin_ids, token=token, notify=notify, hooks=hooks or {})


def _db():
    return C["db"]


def _say(chat, text, **kw):
    return C["say"](chat, text[:3990], **kw)


def _esc(x):
    return C["esc"](x)


def _hook(name, *a):
    f = C["hooks"].get(name)
    if f:
        try:
            return f(*a)
        except Exception:
            log.exception("hook %s", name)


def kb(rows):
    return {"inline_keyboard": rows}


def B(text, data):
    return {"text": text, "callback_data": "bt:" + data}


def _answer(cb, text="", alert=False):
    C["tg"]("answerCallbackQuery", callback_query_id=cb["id"], text=text[:190], show_alert=alert)


def _clear_buttons(cb):
    if _hook("edited"):     # сообщение уже заменено новым меню — его кнопки не трогаем
        return
    try:
        m = cb.get("message") or {}
        C["tg"]("editMessageReplyMarkup", chat_id=m["chat"]["id"], message_id=m["message_id"], reply_markup={"inline_keyboard": []})
    except Exception:
        pass


# ───────────────────────── роли ─────────────────────────
_ADM = {"t": 0, "ids": []}
_SELLER = {}


def _admins():
    if time.time() - _ADM["t"] > 60:
        _ADM["ids"], _ADM["t"] = list(C["admin_ids"]()), time.time()
    return _ADM["ids"]


def role(chat):
    """('admin', 'admin') | ('seller', id пользователя) | (None, None)."""
    if chat in _admins():
        return "admin", "admin"
    c = _SELLER.get(chat)
    if not c or time.time() - c[0] > 600:
        uid = None
        try:
            for val in (chat, str(chat)):
                for d in _db().collection("users").where("telegramChatId", "==", val).limit(5).stream():
                    if (d.to_dict() or {}).get("role") == "seller":
                        uid = d.id
                        break
                if uid:
                    break
        except Exception:
            log.exception("seller lookup")
        c = _SELLER[chat] = (time.time(), uid)
    return ("seller", c[1]) if c[1] else (None, None)


def _can_edit(chat, p):
    r, uid = role(chat)
    return r == "admin" or (r == "seller" and p.get("sellerId") == uid)


# ───────────────────────── картинки ─────────────────────────
def _sniff(raw):
    if raw[:3] == b"\xff\xd8\xff":
        return "jpg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    if raw[:4] == b"GIF8":
        return "gif"
    return None


def _download(url):
    for _ in range(2):
        try:
            r = requests.get(url, timeout=40)
            if r.status_code == 200 and r.content and len(r.content) <= 15 * 1024 * 1024 and _sniff(r.content):
                return r.content
            if r.status_code in (403, 404, 410):
                return None
        except Exception as e:
            log.warning("download %s: %s", url[:80], e)
        time.sleep(1.5)
    return None


def _safe_id(pid):
    return re.sub(r"[^\w\-]", "_", str(pid))[:80]


def _tg_download(file_id):
    if str(file_id).startswith("wa:"):          # файл прислан из WhatsApp
        import wa_channel
        return wa_channel.download_media(file_id)
    r = C["tg"]("getFile", file_id=file_id)
    if not r or not r.get("file_path"):
        return None
    try:
        resp = requests.get("https://api.telegram.org/file/bot%s/%s" % (C["token"], r["file_path"]), timeout=180)
        return resp.content if resp.status_code == 200 else None
    except Exception as e:
        log.warning("tg download: %s", e)
        return None


def _one_image(prefix, src, files, st, tag="i0"):
    """data:-картинка или http-ссылка -> путь catalog/img/... (байты кладутся в files). Прочее возвращается как есть."""
    if not isinstance(src, str) or not src:
        return None
    if src.startswith(cs.IMG_DIR + "/"):
        return src
    raw = None
    if src.startswith("data:image/"):
        m = DATA_RE.match(src)
        try:
            raw = base64.b64decode(m.group(2)) if m else None
        except Exception:
            raw = None
        if raw is None:
            st["bad"] += 1
            return src
    elif src.startswith("http"):
        raw = _download(src)
        if raw is None:
            st["dl_fail"] += 1
            return src
    else:
        return src
    h = hashlib.sha1(raw).hexdigest()[:10]
    path = "%s/%s_%s_%s.%s" % (cs.IMG_DIR, _safe_id(prefix), tag, h, _sniff(raw) or "jpg")
    files[path] = raw
    return path


def _convert_list(pid, arr, kind, files, st):
    out = []
    for i, src in enumerate(arr or []):
        p = _one_image(pid, src, files, st, "%s%d" % (kind, i))
        if p:
            out.append(p)
    return out


# ───────────────────────── ИИ (OpenRouter) ─────────────────────────
def _tree_text():
    out = []
    subs = cs.subcatalogs()
    for c in cs.catalogs():
        out.append('Каталог id=%s "%s"' % (c["id"], c.get("name")))
        for s in subs:
            if s.get("catalogId") == c["id"]:
                out.append('  Подкаталог id=%s "%s"' % (s["id"], s.get("name")))
    return "\n".join(out)


def _ai_prompt(name, tree):
    return ('Ты — опытный копирайтер интернет-магазина. Для товара с названием "%s" верни строго JSON без markdown-обёртки и без пояснений, в формате:\n'
            '{"description":"подробное продающее описание товара на русском языке","brand":"бренд, если он очевиден из названия, иначе пустая строка",'
            '"characteristics":[{"key":"Название параметра","value":"Значение"}, ...]%s}\n'
            '%s\n'
            'Требования к description:\n'
            '- Пиши развёрнуто, 4-6 предложений (не менее 400 знаков), в 2 смысловых части: сначала что это за товар и его ключевые преимущества, затем — для кого он подходит и в каких ситуациях пригодится.\n'
            '- Раскрой реальные особенности именно этой модели/товара (материалы, технологии, дизайн, функциональность), а не общие фразы.\n'
            '- Пиши живым, естественным языком уверенного продавца, без канцелярита и без markdown-разметки (**, #, списков) — просто связный текст абзацем.\n\n'
            'Требования к characteristics:\n'
            '- Дай от 8 до 15 характеристик — максимально полный набор параметров, реально важных для этой категории товара.\n'
            '- Для электроники: экран (диагональ, тип, разрешение), процессор, память (ОЗУ и накопитель), камеры, батарея и зарядка, ОС, материал корпуса, вес, габариты, защита (IP), сеть/связь, цвет и т.п. — что применимо.\n'
            '- Для одежды/обуви: материал и состав, сезонность, страна производства, размерная сетка, уход, особенности кроя, застёжка и т.п.\n'
            '- Для прочих категорий подбирай по аналогии максимально полный набор реальных технических/потребительских параметров.\n'
            '- Обязательно добавь «Производитель» и «Страна производства», если это известно.\n'
            '- Значения должны быть точными и правдоподобными для этой конкретной модели; если это известный товар — используй его реальные характеристики, а не выдумывай наугад.\n'
            '- Каждое значение — короткое и конкретное (без длинных пояснений внутри value).\n\n'
            'Отвечай только на русском языке.') % (
        name.replace('"', "'"),
        ',"catalogId":"id каталога из списка","subcatalogId":"id подкаталога из списка или пустая строка"' if tree else "",
        ("Выбери для товара самый подходящий каталог и подкаталог СТРОГО из этого списка (id копируй точно, подкаталог должен принадлежать выбранному каталогу):\n" + tree) if tree else "")


def ai_fill(name):
    """Описание, характеристики, бренд, каталог/подкаталог от ИИ. Бросает RuntimeError('no-key' | 'bad-json' | 'api-error-N' | 'network')."""
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise RuntimeError("no-key")
    model = os.environ.get("OPENROUTER_MODEL", "").strip() or "openai/gpt-4o-mini"
    try:
        r = requests.post("https://openrouter.ai/api/v1/chat/completions", timeout=90,
                          headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "X-Title": "KORVON.SHOP bot"},
                          json={"model": model, "temperature": 0.4, "messages": [{"role": "user", "content": _ai_prompt(name, _tree_text())}]})
    except Exception:
        raise RuntimeError("network")
    if r.status_code >= 400:
        raise RuntimeError("api-error-%d" % r.status_code)
    try:
        text = r.json()["choices"][0]["message"]["content"]
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
        j = json.loads(text)
        if not isinstance(j.get("description"), str):
            raise ValueError
    except Exception:
        raise RuntimeError("bad-json")
    chars = [{"key": str(c["key"]).strip(), "value": str(c["value"]).strip()} for c in (j.get("characteristics") or [])
             if isinstance(c, dict) and c.get("key") and c.get("value")]
    cat, sub = str(j.get("catalogId") or ""), str(j.get("subcatalogId") or "")
    if not cs.get_catalog(cat):
        cat, sub = "", ""
    elif sub and (cs.get_sub(sub) or {}).get("catalogId") != cat:
        sub = ""
    return {"desc": j["description"].strip(), "chars": chars, "brand": str(j.get("brand") or "").strip(), "catId": cat, "subId": sub}


AI_ERR = {"no-key": "ключ OPENROUTER_API_KEY не задан", "bad-json": "ИИ вернул неожиданный ответ", "network": "нет соединения с OpenRouter",
          "api-error-401": "ключ OpenRouter отклонён", "api-error-402": "на счёте OpenRouter нет средств", "api-error-429": "лимит запросов OpenRouter"}


# ───────────────────────── меню ─────────────────────────
def show_menu(chat):
    r, _ = role(chat)
    if r == "admin":
        rows = [[B("🆕 Новая публикация", "new")], [B("📦 Товары", "pl:0")], [{"text": "🧾 Заказы клиентов", "callback_data": "so:wl"}], [B("📁 Каталоги и подкаталоги", "cm")],
                [B("📥 Опубликовать данные JSON", "imp")], [B("📊 Статус каталога", "st")], [{"text": "📢 Каналы", "callback_data": "so:chl"}, {"text": "📢 Опубликовать все", "callback_data": "so:pba"}], [{"text": "🔥 Firebase сайта", "callback_data": "so:fbl"}], [{"text": "💰 Прайс-листы", "callback_data": "pr:l"}], [B("🗑 Очистить GitHub", "cl")]]
        txt = "<b>Меню администратора</b>"
    elif r == "seller":
        rows = [[B("🆕 Новая публикация", "new")], [B("📦 Мои товары", "pl:0")]]
        txt = "<b>Меню продавца</b>"
    else:
        return _say(chat, "Это меню доступно администратору и продавцам. Продавцу нужно привязать Telegram в профиле на сайте (включить уведомления в Telegram).")
    if not _hook("inplace") and PANEL.get(chat):    # меню по команде: старое меню убираем, чтобы не копились
        try:
            C["tg"]("deleteMessage", chat_id=chat, message_id=PANEL.pop(chat))
        except Exception:
            pass
    r = _say(chat, txt, reply_markup=kb(rows))
    if isinstance(r, dict) and r.get("message_id"):
        PANEL[chat] = r["message_id"]


def command(chat, cmd, text=""):
    """Команды /menu /newproduct /products /catalogs /newcat /newsub /import. True — обработана."""
    if cmd not in ("/menu", "/newproduct", "/newprod", "/addproduct", "/products", "/catalogs", "/newcat", "/newsub", "/import"):
        return False
    r, _ = role(chat)
    if not r:
        _say(chat, "Команда доступна администратору и продавцам (продавцу нужно привязать Telegram в профиле на сайте).")
        return True
    if cmd == "/menu":
        show_menu(chat)
    elif cmd in ("/newproduct", "/newprod", "/addproduct"):
        _new_product(chat)
    elif cmd == "/products":
        parts = text.split(None, 1)
        LISTQ[chat] = parts[1].strip() if len(parts) > 1 else ""
        _list(chat, 0)
    elif r != "admin":
        _say(chat, "Только для администратора.")
    elif cmd == "/catalogs":
        _cat_menu(chat)
    elif cmd == "/newcat":
        _cat_new(chat)
    elif cmd == "/newsub":
        _sub_pick_cat(chat)
    elif cmd == "/import":
        _import_help(chat)
    return True


def cancel(chat):
    return NEW.pop(chat, None) is not None


def active(chat):
    return chat in NEW


# ───────────────────────── ИМПОРТ РЕЗЕРВНОЙ КОПИИ ─────────────────────────
def _clear_job(chat):
    try:
        if not cs.ready() or not cs.STATE["loaded"]:
            return _say(chat, "❌ GitHub не настроен или недоступен.")
        try:   # копия на всякий случай
            requests.post("https://api.telegram.org/bot%s/sendDocument" % C["token"], data={"chat_id": chat, "caption": "Копия каталога перед очисткой"},
                          files={"document": ("catalog-backup.json", cs.snapshot_bytes())}, timeout=120)
        except Exception:
            log.exception("clear backup")
        _say(chat, "⏳ Удаляю каталог и фото в GitHub…")
        p, c, sc, im = cs.clear_all()
        _say(chat, "✅ <b>GitHub очищен.</b> Удалено: товаров %d, каталогов %d, подкаталогов %d, фото %d.\n\nТеперь отправьте новый JSON-файл (📥 Опубликовать данные JSON) — товары и каталоги сохранятся заново." % (p, c, sc, im))
    except Exception as e:
        log.exception("clear_all")
        _say(chat, "❌ Не удалось очистить GitHub: <code>%s</code>\nПроверьте /status и повторите." % _esc(str(e)[:300]))


def _import_help(chat):
    if not cs.ready() or not cs.STATE["loaded"]:
        return _say(chat, "❌ GitHub не настроен (GH_TOKEN / GH_REPO) или недоступен — товары сохранять некуда. Проверьте переменные бота.")
    _say(chat, "📥 <b>Опубликовать данные JSON</b>\nОтправьте файл резервной копии (<code>korvon-backup-….json</code>, можно .gz или .zip), скачанный в старом приложении: "
               "Админка → Резерв (отметьте коллекции и «Включить фото товаров»).\n\n"
               "• клиенты, заказы, чаты, промокоды, настройки → в новый Firebase\n• товары, каталоги, подкаталоги, фото → в GitHub\n\n"
               "Файлы больше 20 МБ Telegram боту не отдаёт — тогда присылайте копию частями (по нескольку коллекций). Можно слать несколько файлов подряд.")


def _ts_json(v):
    if isinstance(v, dict):
        if len(v) == 1 and isinstance(v.get("__ts"), (int, float)):
            ms = v["__ts"]
            return {"seconds": int(ms // 1000), "nanoseconds": int((ms % 1000) * 1e6)}
        return {k: _ts_json(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_ts_json(x) for x in v]
    return v


def _revive(v):
    if isinstance(v, dict):
        if len(v) == 1 and isinstance(v.get("__ts"), (int, float)):
            return datetime.fromtimestamp(v["__ts"] / 1000.0, tz=timezone.utc)
        return {k: _revive(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_revive(x) for x in v]
    return v


def _parse_backup(raw):
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    elif raw[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(raw))
        name = next((n for n in z.namelist() if n.lower().endswith(".json")), None)
        if not name:
            raise ValueError("в архиве нет .json файла")
        raw = z.read(name)
    data = json.loads(raw.decode("utf-8-sig"))
    cols = data.get("collections") if isinstance(data, dict) else None
    if not isinstance(cols, dict) or not cols:
        raise ValueError("это не резервная копия KORVON.SHOP (нет раздела collections)")
    return data


def on_document(chat, m):
    """Админ прислал файл. True — распознан как копия (или отклонён с пояснением)."""
    if role(chat)[0] != "admin":
        return False
    doc = m.get("document") or {}
    name = (doc.get("file_name") or "").lower()
    if not re.search(r"\.(json|gz|zip)$", name):
        return False
    if not cs.ready() or not cs.STATE["loaded"]:
        _say(chat, "❌ GitHub не настроен или недоступен (GH_TOKEN / GH_REPO) — товары сохранять некуда. Проверьте переменные бота и /catalog.")
        return True
    for t, p in list(PENDING.items()):
        if time.time() - p["at"] > 6 * 3600:
            PENDING.pop(t, None)
    _say(chat, "⏳ Читаю файл <code>%s</code>…" % _esc(doc.get("file_name")))
    raw = _tg_download(doc["file_id"])
    if raw is None:
        _say(chat, "❌ Не удалось скачать файл. Telegram разрешает боту брать файлы только до 20 МБ.\nВыгрузите копию по частям (в «Резерве» отмечайте не все коллекции сразу) и пришлите файлы по очереди.")
        return True
    try:
        data = _parse_backup(raw)
    except Exception as e:
        _say(chat, "❌ Не получилось прочитать копию: <code>%s</code>" % _esc(str(e)[:300]))
        return True
    cols = data["collections"]
    lines, with_img = [], 0
    for cname, items in cols.items():
        n = len(items) if isinstance(items, list) else 0
        extra = ""
        if cname == "chats":
            extra = " (+ сообщения: %d)" % sum(len(i.get("messages") or []) for i in items if isinstance(i, dict))
        dest = "GitHub" if cname in STORE_COLS else "Firebase"
        lines.append("• %s — %d → %s%s" % (_esc(cname), n, dest, extra))
        if cname == "products":
            for it in items:
                d = (it or {}).get("data") or {}
                if any(isinstance(x, str) and (x.startswith("data:image/") or x.startswith("http")) for x in (d.get("images") or []) + (d.get("thumbs") or [])):
                    with_img += 1
    tok = uuid.uuid4().hex[:8]
    PENDING[tok] = {"chat": chat, "data": data, "at": time.time()}
    txt = "<b>Резервная копия</b>%s\n%s" % ((" от " + _esc(str(data.get("exportedAt"))[:16].replace("T", " "))) if data.get("exportedAt") else "", "\n".join(lines))
    if "products" in cols:
        txt += ("\n\nФото %d товаров перенесу в GitHub." % with_img) if with_img else "\n\n⚠️ В товарах нет фото (копия скачана без галочки «Включить фото товаров»)."
    if "users" in cols:
        txt += "\n⚠️ Пароли пользователей в копию не попадают — клиентам придётся задать пароль заново."
    txt += "\n\nЗаписать? Документы с теми же id будут перезаписаны."
    _say(chat, txt, reply_markup=kb([[B("✅ Импортировать", "bi:%s:y" % tok), B("✖️ Отмена", "bi:%s:n" % tok)]]))
    return True


def _import_job(chat, data):
    db = _db()
    cols = data["collections"]
    t0 = time.time()
    st = {"bad": 0, "dl_fail": 0}
    done = {}
    last_msg = [time.time()]

    def progress(text):
        if time.time() - last_msg[0] > 20:
            last_msg[0] = time.time()
            _say(chat, text)

    def maybe_flush_images():
        if len(cs._files) >= cs.CHUNK:
            cs.flush(images_only=True)

    # 1) каталоги и подкаталоги → GitHub
    for item in cols.get("catalogs") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        d, files = _ts_json(item.get("data") or {}), {}
        cid = str(item["id"])
        c = {"id": cid, "name": d.get("name") or cid, "image": _one_image("c" + cid, d.get("image"), files, st, "c"),
             "createdAt": d.get("createdAt") or {"seconds": 0, "nanoseconds": 0}}
        if d.get("tgTopicLink"):
            c["tgTopicLink"] = d["tgTopicLink"]
        cs.put_catalog(c, files, now=False)
        done["catalogs"] = done.get("catalogs", 0) + 1
        maybe_flush_images()
    for item in cols.get("subcatalogs") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        d, files = _ts_json(item.get("data") or {}), {}
        sid = str(item["id"])
        s = {"id": sid, "name": d.get("name") or sid, "catalogId": d.get("catalogId") or "", "image": _one_image("s" + sid, d.get("image"), files, st, "s")}
        if d.get("tgTopicLink"):
            s["tgTopicLink"] = d["tgTopicLink"]
        cs.put_sub(s, files, now=False)
        done["subcatalogs"] = done.get("subcatalogs", 0) + 1
        maybe_flush_images()
    # 2) товары → GitHub
    prods = cols.get("products") or []
    for n, item in enumerate(prods, 1):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        d, files = _ts_json(item.get("data") or {}), {}
        pid = str(item["id"])
        p = {k: d[k] for k in cs.LITE_FIELDS if k in d}
        p["id"] = pid
        p["images"] = _convert_list(pid, d.get("images"), "i", files, st)
        p["thumbs"] = _convert_list(pid, d.get("thumbs"), "t", files, st)
        cs.put_product(p, files, now=False)
        done["products"] = done.get("products", 0) + 1
        maybe_flush_images()
        if n % 25 == 0:
            progress("⏳ Импорт товаров: %d из %d…" % (n, len(prods)))
    # 3) остальное → Firebase
    order = sorted([c for c in cols if c not in STORE_COLS], key=lambda c: (c == "chats", c))
    for cname in order:
        items = cols.get(cname)
        if not isinstance(items, list) or not re.fullmatch(r"[A-Za-z0-9_\-]+", cname):
            continue
        batch, ops, size, n = db.batch(), 0, 0, 0
        for item in items:
            if not isinstance(item, dict) or item.get("id") in (None, ""):
                continue
            body = _revive(item.get("data") or {})
            ref = db.collection(cname).document(str(item["id"]))
            batch.set(ref, body, merge=(cname == "settings"))
            ops += 1
            size += len(json.dumps(body, default=str))
            n += 1
            for msg in item.get("messages") or []:
                if isinstance(msg, dict) and msg.get("id"):
                    batch.set(ref.collection("messages").document(str(msg["id"])), _revive(msg.get("data") or {}))
                    ops += 1
            if ops >= 200 or size > 4_000_000:
                batch.commit()
                batch, ops, size = db.batch(), 0, 0
        if ops:
            batch.commit()
        done[cname] = n
        progress("⏳ Записано в Firebase: %s (%d)…" % (cname, n))
    # 4) коммит GitHub (catalog.json + фото)
    cs.flush()
    lines = ["• %s — %d (%s)" % (_esc(c), n, "GitHub" if c in STORE_COLS else "Firebase") for c, n in done.items()]
    txt = "✅ <b>Импорт завершён</b> за %d сек.\n%s" % (time.time() - t0, "\n".join(lines) or "—")
    if st["dl_fail"]:
        txt += "\n\n⚠️ Не скачались %d фото по ссылкам (старое хранилище Firebase уже недоступно?). У этих товаров осталась старая ссылка." % st["dl_fail"]
    if st["bad"]:
        txt += "\n⚠️ Повреждённых фото: %d." % st["bad"]
    if done.get("products") or done.get("catalogs"):
        txt += "\n\nКаталог опубликован в GitHub — сайт обновится через 1–3 минуты."
    _say(chat, txt)


def _cb_import(cb, arg):
    tok, _, ans = arg.partition(":")
    p = PENDING.get(tok)
    chat = cb["from"]["id"]
    if not p:
        return _answer(cb, "Файл уже обработан или устарел — пришлите его заново", True)
    _clear_buttons(cb)
    PENDING.pop(tok, None)
    if ans != "y":
        return _answer(cb, "Отменено")
    _answer(cb, "Начинаю импорт")
    _say(chat, "⏳ Импорт запущен. Это может занять несколько минут — не отключайте бота.")

    def run():
        try:
            _import_job(chat, p["data"])
        except Exception as e:
            log.exception("import")
            _say(chat, "❌ Импорт остановился: <code>%s</code>\nУже записанное сохранено. Отправьте файл снова — документы с теми же id просто перезапишутся." % _esc(str(e)[:400]))
    threading.Thread(target=run, name="backup-import", daemon=True).start()


# ───────────────────────── ТОВАР: карточка создания/правки ─────────────────────────
def _num(text):
    try:
        v = float(str(text).replace(",", ".").replace(" ", ""))
        return int(v) if v == int(v) else v
    except Exception:
        return None


def _csv(text):
    return [x.strip() for x in re.split(r"[,;\n]", text or "") if x.strip()][:30]


def _new_product(chat):
    if not cs.ready() or not cs.STATE["loaded"]:
        return _say(chat, "❌ Хранилище GitHub не настроено (GH_TOKEN / GH_REPO) или недоступно — товар сохранить некуда.")
    r, uid = role(chat)
    NEW[chat] = {"kind": "prod", "mode": "new", "pid": None, "uid": uid, "step": "name", "d": {}, "photos": [], "opts": []}
    _say(chat, "🛍 <b>Новая публикация</b>\nНазвание товара?\n\n/cancel — отменить")


def _start_edit(chat, pid, quick=None):
    p = cs.get_product(pid)
    if not p:
        return _say(chat, "Товар не найден.")
    if not _can_edit(chat, p):
        return _say(chat, "Это не ваш товар.")
    d = {"name": p.get("name"), "price": p.get("price"), "oldPrice": p.get("oldPrice"), "optPrice": p.get("optPrice"), "brand": p.get("brand"),
         "articul": p.get("articul"), "promoLabel": p.get("promoLabel"), "desc": p.get("desc") or p.get("description") or "",
         "chars": list(p.get("characteristics") or []), "colors": list(p.get("colors") or []), "sizes": list(p.get("sizes") or []),
         "catId": p.get("catalogId") or "", "subId": p.get("subcatalogId") or "", "stockQty": p.get("stockQty"), "inStock": p.get("inStock") is not False}
    NEW[chat] = {"kind": "prod", "mode": "edit", "pid": pid, "uid": role(chat)[1], "step": "card", "d": d, "opts": [],
                 "photos": [{"path": x} for x in (p.get("images") or [])], "old": dict(p)}
    if quick == "stock":
        NEW[chat]["quick"] = True
        return _ask_field(chat, NEW[chat], "stock")
    _card(chat, NEW[chat])


def _stock_text(d):
    if d.get("stockQty") is not None:
        return "%s шт" % d["stockQty"] if d["stockQty"] > 0 else "нет в наличии (0 шт)"
    return "в наличии (без учёта)" if d.get("inStock", True) else "нет в наличии"


def _card_text(s):
    d = s["d"]
    cat, sub = cs.name_of("catalogs", d.get("catId")), cs.name_of("subcatalogs", d.get("subId"))
    desc = (d.get("desc") or "").strip()
    chars = d.get("chars") or []
    lines = ["<b>%s</b>" % ("Карточка товара" if s["mode"] == "new" else "Правка товара"),
             "• Название: %s" % _esc(d.get("name") or "—"),
             "• Цена: %s" % (d.get("price") if d.get("price") is not None else "❗ не указана"),
             "• Старая цена: %s" % (d.get("oldPrice") or "—"),
             "• Бренд: %s" % _esc(d.get("brand") or "—"),
             "• Цвета: %s" % _esc(", ".join(d.get("colors") or []) or "—"),
             "• Размеры: %s" % _esc(", ".join(d.get("sizes") or []) or "—"),
             "• Наличие: %s" % _stock_text(d),
             "• Каталог: %s" % (_esc(cat) if cat else "❗ не выбран"),
             "• Подкаталог: %s" % (_esc(sub) if sub else "—"),
             "• Артикул: %s" % _esc(d.get("articul") or "—"),
             "• Метка акции: %s" % _esc(d.get("promoLabel") or "—"),
             "• Фото: %s" % (str(len(s["photos"])) if s["photos"] else "❗ нет"),
             "• Характеристик: %d" % len(chars),
             "• Описание: %s" % (_esc(desc[:160]) + ("…" if len(desc) > 160 else "") if desc else "—")]
    return "\n".join(lines)


def _card_kb(s):
    save = "✅ Создать" if s["mode"] == "new" else "💾 Сохранить"
    return kb([
        [B("✏️ Название", "f:name"), B("💰 Цена", "f:price"), B("🏷 Старая цена", "f:oldPrice")],
        [B("🏢 Бренд", "f:brand"), B("🎨 Цвета", "f:colors"), B("📏 Размеры", "f:sizes")],
        [B("📦 Наличие", "f:stock"), B("📁 Каталог", "f:cat"), B("🔢 Артикул", "f:articul")],
        [B("📝 Описание", "f:desc"), B("⚙️ Характеристики", "f:chars")],
        [B("📸 Фото (%d)" % len(s["photos"]), "f:photos"), B("🔖 Метка акции", "f:promoLabel")],
        [B("🤖 ИИ заново", "ai")],
        [B(save, "save"), B("✖️ Отмена", "no")]])


def _card(chat, s):
    s["step"], s["field"] = "card", None
    _say(chat, _card_text(s), reply_markup=_card_kb(s))


FIELD_HELP = {
    "name": ("Название товара?", False), "price": ("Цена (число)?", False),
    "oldPrice": ("Старая цена (число). Чтобы убрать — «-».", True), "brand": ("Бренд? Чтобы убрать — «-».", True),
    "colors": ("Цвета через запятую, например: чёрный, белый, синий. Чтобы убрать — «-».", True),
    "sizes": ("Размеры через запятую, например: S, M, L. Чтобы убрать — «-».", True),
    "articul": ("Артикул? Чтобы убрать — «-».", True), "promoLabel": ("Метка акции (короткий текст на карточке)? Чтобы убрать — «-».", True),
    "desc": ("Описание товара (текстом). Чтобы убрать — «-».", True),
    "chars": ("Характеристики — по одной в строке в виде «Параметр: значение». Заменят все текущие. Чтобы убрать — «-».", True)}


def _ask_field(chat, s, field):
    s["step"], s["field"] = "field", field
    if field == "stock":
        return _say(chat, "📦 Наличие. Введите количество на складе числом (0 — нет в наличии) или выберите:",
                    reply_markup=kb([[B("✅ В наличии (без учёта)", "sk:in"), B("🚫 Нет в наличии", "sk:out")], [B("↩️ Назад", "back")]]))
    if field == "cat":
        return _pick_cat_for_product(chat, s)
    if field == "photos":
        s["step"] = "photos"
        return _say(chat, "📸 Отправьте фото товара (до %d, можно несколько подряд). Сейчас: %d. Первое фото — главное." % (MAX_PHOTOS, len(s["photos"])),
                    reply_markup=kb([[B("✅ Готово", "back"), B("🗑 Удалить все фото", "pdel")]]))
    txt, optional = FIELD_HELP[field]
    _say(chat, txt, reply_markup=kb([[B("↩️ Назад", "back")]]))


def _pick_cat_for_product(chat, s):
    cats = cs.catalogs()
    if not cats:
        s["step"] = "card"
        return _say(chat, "Каталогов пока нет. Администратор может создать их в меню → «Каталоги и подкаталоги».", reply_markup=_card_kb(s))
    s["opts"], s["step"], s["field"] = cats, "cat", "cat"
    rows = [[B(c.get("name", "")[:40], "c:%d" % i)] for i, c in enumerate(cats)]
    rows.append([B("↩️ Назад", "back")])
    _say(chat, "Каталог товара?", reply_markup=kb(rows))


def _set_field(chat, s, field, text):
    d = s["d"]
    t = (text or "").strip()
    clear = t in ("-", "—")
    if field == "name":
        if not t:
            return _say(chat, "Напишите название текстом.")
        d["name"] = t[:150]
    elif field == "price":
        v = _num(t)
        if v is None or v <= 0:
            return _say(chat, "Введите цену числом, например 1250")
        d["price"] = v
    elif field in ("oldPrice",):
        if clear:
            d["oldPrice"] = None
        else:
            v = _num(t)
            if v is None or v < 0:
                return _say(chat, "Введите число или «-».")
            d["oldPrice"] = v or None
    elif field in ("brand", "articul", "promoLabel"):
        d[field] = None if clear else t[:100]
    elif field in ("colors", "sizes"):
        d[field] = [] if clear else _csv(t)
    elif field == "desc":
        d["desc"] = "" if clear else t[:4000]
    elif field == "chars":
        if clear:
            d["chars"] = []
        else:
            out = []
            for ln in t.split("\n"):
                if ":" in ln:
                    k, _, v = ln.partition(":")
                    if k.strip() and v.strip():
                        out.append({"key": k.strip()[:80], "value": v.strip()[:200]})
            if not out:
                return _say(chat, "Не вижу строк вида «Параметр: значение». Попробуйте ещё раз или «-».")
            d["chars"] = out[:40]
    elif field == "stock":
        v = _num(t)
        if v is None or v < 0:
            return _say(chat, "Введите количество числом (0 — нет в наличии) или нажмите кнопку.")
        d["stockQty"], d["inStock"] = int(v), int(v) > 0
    if s.get("quick"):
        return _save(chat, s)
    _card(chat, s)


def _ai_job(chat, s, overwrite_cat=False):
    d = s["d"]
    try:
        r = ai_fill(d["name"])
    except RuntimeError as e:
        code = str(e)
        _say(chat, "⚠️ ИИ не сработал: %s. Описание и характеристики можно ввести вручную." % AI_ERR.get(code, code))
        return _card(chat, s)
    d["desc"], d["chars"] = r["desc"], r["chars"]
    if r["brand"] and not d.get("brand"):
        d["brand"] = r["brand"][:100]
    if (overwrite_cat or not d.get("catId")) and r["catId"]:
        d["catId"], d["subId"] = r["catId"], r["subId"]
    _say(chat, "🤖 ИИ заполнил описание, характеристики%s. Проверьте и поправьте при необходимости." % (", каталог и подкаталог" if r["catId"] else ""))
    _card(chat, s)


# ───────────────────────── сохранение товара ─────────────────────────
def _after_save(pid, p, old):
    """Уведомления после сохранения: общие для бота и для приложения."""
    if old:
        if old.get("price") is not None and p.get("price") is not None and p["price"] < old["price"]:
            _hook("watchers", pid, "price", p, old)
        if old.get("inStock") is False and p.get("inStock"):
            _hook("watchers", pid, "stock", p, old)
    else:
        _hook("promo_enqueue", pid)
        _hook("channel_post", pid)


# ───────────── сохранение товара из приложения (админка сайта → /api/admin/product) ─────────────
API_MAX_PHOTOS = 10


def _s(v, n):
    return str(v).strip()[:n] if v is not None else ""


def _opt_num(v):
    if v in (None, "", False):
        return None
    x = _num(v)
    return x if (x is not None and x >= 0) else None


def api_save_product(tg_id, body):
    """Создать/изменить товар по запросу из приложения. Права как в боте: админ — любые товары, продавец — свои.
    body: {id?, ...поля товара}. При правке меняются только присланные поля (можно прислать {id, inStock} и т.п.).
    Возвращает (код, dict)."""
    r, uid = role(tg_id)
    if r not in ("admin", "seller"):
        return 403, {"ok": False, "error": "Только для администратора и продавцов бота."}
    if not cs.ready() or not cs.STATE["loaded"]:
        return 503, {"ok": False, "error": "Хранилище GitHub не настроено или недоступно (GH_TOKEN / GH_REPO)."}
    pid = _s(body.get("id"), 80)
    old = cs.get_product(pid) if pid else None
    if pid and not old:
        return 404, {"ok": False, "error": "Товар не найден (возможно, удалён)."}
    if old and not _can_edit(tg_id, old):
        return 403, {"ok": False, "error": "Это не ваш товар."}
    st = {"bad": 0, "dl_fail": 0}
    files = {}
    p = dict(old) if old else {}
    has = lambda k: k in body

    if not old or has("name"):
        name = _s(body.get("name"), 150)
        if not name:
            return 400, {"ok": False, "error": "Укажите название товара."}
        p["name"] = name
    if not old or has("price"):
        price = _num(body.get("price"))
        if price is None or price <= 0:
            return 400, {"ok": False, "error": "Укажите цену числом больше нуля."}
        p["price"] = price
    for k in ("oldPrice", "optPrice"):
        if has(k):
            p[k] = _opt_num(body.get(k)) or None
    for k, n in (("brand", 100), ("articul", 100), ("promoLabel", 100)):
        if has(k):
            p[k] = _s(body.get(k), n) or None
    if has("desc"):
        p["desc"] = _s(body.get("desc"), 4000)
    if has("characteristics"):
        ch = []
        for c in (body.get("characteristics") or [])[:40]:
            if isinstance(c, dict) and _s(c.get("key"), 80) and _s(c.get("value"), 200):
                ch.append({"key": _s(c["key"], 80), "value": _s(c["value"], 200)})
        p["characteristics"] = ch
    for k in ("colors", "sizes"):
        if has(k):
            p[k] = [_s(x, 40) for x in (body.get(k) or [])[:30] if _s(x, 40)]
    if has("sizePrices"):
        sp = body.get("sizePrices")
        out = {}
        if isinstance(sp, dict):
            for kk, vv in list(sp.items())[:30]:
                v = _opt_num(vv)
                if v:
                    out[_s(kk, 40)] = v
        p["sizePrices"] = out or None
    if has("wholesale"):
        w = body.get("wholesale")
        if isinstance(w, dict) and w.get("enabled"):
            p["wholesale"] = {"enabled": True, "desc": _s(w.get("desc"), 500), "price": _opt_num(w.get("price")) or 0,
                              "minQty": max(1, int(_opt_num(w.get("minQty")) or 1))}
        else:
            p["wholesale"] = None
    if has("catalogId") or not old:
        cat = _s(body.get("catalogId"), 80)
        if not cs.get_catalog(cat):
            return 400, {"ok": False, "error": "Выберите каталог товара."}
        p["catalogId"] = cat
        sub = _s(body.get("subcatalogId"), 80)
        p["subcatalogId"] = sub if (sub and (cs.get_sub(sub) or {}).get("catalogId") == cat) else ""
    if has("stockQty"):
        q = _opt_num(body.get("stockQty"))
        p["stockQty"] = int(q) if q is not None else None
        p["inStock"] = (p["stockQty"] > 0) if p["stockQty"] is not None else bool(body.get("inStock", True))
    elif has("inStock"):      # только переключатель «в наличии» (количество не трогаем)
        p["inStock"] = bool(body.get("inStock"))
    elif not old:
        p["stockQty"], p["inStock"] = None, True

    # «Под заказ» (доставка из Москвы в Таджикистан): цена за 1 шт. и штук в пачке, продажа только пачками
    if has("preorder"):
        po = body.get("preorder")
        if isinstance(po, dict) and po.get("enabled"):
            unit = _opt_num(po.get("unitPrice"))
            pack = _opt_num(po.get("packQty"))
            if not unit or unit <= 0:
                return 400, {"ok": False, "error": "Под заказ: укажите цену за 1 штуку числом больше нуля."}
            if not pack or int(pack) < 1 or int(pack) > 100000:
                return 400, {"ok": False, "error": "Под заказ: укажите, сколько штук в одной пачке."}
            wt = _num(po.get("packWeight")) if po.get("packWeight") not in (None, "") else None
            if wt is None or wt <= 0 or wt > 100000:
                return 400, {"ok": False, "error": "Под заказ: укажите вес одной пачки в килограммах (нужен для расчёта доставки)."}
            ship, sh = {}, (po.get("ship") if isinstance(po.get("ship"), dict) else {})
            for mth in ("air", "truck"):        # цена доставки за 1 кг и срок; пусто = способ не предлагается
                s_ = sh.get(mth)
                if isinstance(s_, dict):
                    pr = _num(s_.get("price")) if s_.get("price") not in (None, "") else None
                    if pr is not None and pr >= 0:
                        ship[mth] = {"price": pr, "term": _s(s_.get("term"), 60)}
            if not ship:
                return 400, {"ok": False, "error": "Под заказ: укажите цену доставки за 1 кг хотя бы для одного способа (авиа или грузовик)."}
            p["preorder"] = {"enabled": True, "unitPrice": unit, "packQty": int(pack), "packWeight": wt, "ship": ship}
            p["price"] = unit                       # на карточке показывается цена 1 штуки
            p["wholesale"], p["sizePrices"] = None, None
            p["stockQty"], p["inStock"] = None, True   # остатков нет: товар привозят под заказ
        else:
            p["preorder"] = None

    # фото: data:image/… → в GitHub, пути catalog/img/… и http-ссылки остаются; thumbs = те же файлы
    paths = None
    if has("images"):
        imgs = [x for x in (body.get("images") or []) if isinstance(x, str) and x][:API_MAX_PHOTOS]
        pid_for_files = pid or cs.next_id()
        pid = pid_for_files
        paths = []
        for i, src in enumerate(imgs):
            pth = _one_image(pid, src, files, st, "i%d" % i)
            if pth:
                paths.append(pth)
        if st["bad"] or st["dl_fail"]:
            return 400, {"ok": False, "error": "Не удалось разобрать часть фото — попробуйте выбрать их заново."}
    if not old and not paths:
        return 400, {"ok": False, "error": "Добавьте хотя бы одно фото."}
    if not pid:
        pid = cs.next_id()
    drop = []
    if paths is not None:
        p["images"], p["thumbs"] = paths, list(paths)
        if old:
            drop = [x for x in (old.get("images") or []) + (old.get("thumbs") or []) if x not in paths]
            if paths != (old.get("images") or []) or files:
                p["imgHashes"] = body.get("imgHashes") if isinstance(body.get("imgHashes"), list) else []
        else:
            p["imgHashes"] = body.get("imgHashes") if isinstance(body.get("imgHashes"), list) else []
    p["id"] = pid
    p["updatedAt"] = cs._ts_now()
    if not old:
        p.update({"sellerId": uid or "admin", "rating": 5, "ratingCount": 0, "viewCount": 0, "cartCount": 0, "totalSold": 0,
                  "createdAt": cs._ts_now()})
        p.setdefault("wholesale", None)
        p.setdefault("sizePrices", None)
        p.setdefault("preorder", None)
    warn = None
    try:
        cs.put_product(p, files, drop, now=True)
    except Exception as e:      # данные уже в памяти бота, фоновый цикл повторит коммит сам
        log.exception("api save product")
        warn = "Товар принят, но GitHub пока не ответил: бот повторит публикацию сам (%s)." % str(e)[:120]
    try:
        _after_save(pid, p, old)
    except Exception:
        log.exception("after_save")
    try:
        _say(tg_id, "✅ Товар «%s» %s из приложения%s." % (_esc(p["name"]), "изменён" if old else "создан",
                                                         "" if not warn else " (ожидает публикации в GitHub)"))
    except Exception:
        pass
    res = {"ok": True, "id": pid, "created": not old, "name": p["name"], "images": p.get("images") or []}
    if warn:
        res["warn"] = warn
    return 200, res


def api_catalog(tg_id, body):
    """Каталоги и подкаталоги из приложения (только админ). op: new_cat | new_sub | edit_cat | edit_sub | del_cat | del_sub.
    edit_*: меняются только присланные поля (name, image, tgTopicLink; у подкаталога ещё catalogId — перенос вместе с товарами)."""
    r, _uid = role(tg_id)
    if r != "admin":
        return 403, {"ok": False, "error": "Каталоги может менять только администратор."}
    if not cs.ready() or not cs.STATE["loaded"]:
        return 503, {"ok": False, "error": "Хранилище GitHub не настроено или недоступно (GH_TOKEN / GH_REPO)."}
    op, oid = _s(body.get("op"), 20), _s(body.get("id"), 80)
    st, files = {"bad": 0, "dl_fail": 0}, {}
    try:
        if op in ("new_cat", "new_sub"):
            name = _s(body.get("name"), 80)
            if not name:
                return 400, {"ok": False, "error": "Укажите название."}
            cid = _s(body.get("catalogId"), 80)
            if op == "new_sub" and not cs.get_catalog(cid):
                return 400, {"ok": False, "error": "Каталог не найден."}
            oid = cs.next_id()
            img = _one_image(("c" if op == "new_cat" else "s") + oid, body.get("image"), files, st, "c") if body.get("image") else None
            if st["bad"] or st["dl_fail"]:
                return 400, {"ok": False, "error": "Не удалось разобрать фото — выберите его заново."}
            if op == "new_cat":
                obj = {"id": oid, "name": name, "image": img, "createdAt": cs._ts_now()}
                tl = _s(body.get("tgTopicLink"), 300)
                if tl:
                    obj["tgTopicLink"] = tl
                cs.put_catalog(obj, files)
            else:
                obj = {"id": oid, "name": name, "catalogId": cid, "image": img}
                cs.put_sub(obj, files)
            return 200, {"ok": True, "item": obj}
        if op in ("edit_cat", "edit_sub"):
            is_cat = op == "edit_cat"
            old = cs.get_catalog(oid) if is_cat else cs.get_sub(oid)
            if not old:
                return 404, {"ok": False, "error": "Не найдено (возможно, удалено)."}
            new, drop, moved = dict(old), [], 0
            if "name" in body:
                name = _s(body.get("name"), 80)
                if not name:
                    return 400, {"ok": False, "error": "Укажите название."}
                new["name"] = name
            if "tgTopicLink" in body:
                tl = _s(body.get("tgTopicLink"), 300)
                if tl:
                    new["tgTopicLink"] = tl
                else:
                    new.pop("tgTopicLink", None)
            if body.get("image"):
                img = _one_image(("c" if is_cat else "s") + oid, body.get("image"), files, st, "c")
                if st["bad"] or st["dl_fail"]:
                    return 400, {"ok": False, "error": "Не удалось разобрать фото — выберите его заново."}
                new["image"] = img
                if old.get("image") and old["image"] != img and str(old["image"]).startswith(cs.IMG_DIR + "/"):
                    drop = [old["image"]]
            if not is_cat and "catalogId" in body:
                cid = _s(body.get("catalogId"), 80)
                if not cs.get_catalog(cid):
                    return 400, {"ok": False, "error": "Каталог не найден."}
                if cid != old.get("catalogId"):
                    new["catalogId"] = cid
                    for p in cs.products():     # у товаров каталог и подкаталог — разные поля: переносим их вместе
                        if p.get("subcatalogId") == oid:
                            cs.put_product(dict(p, catalogId=cid, updatedAt=cs._ts_now()), {}, [], now=False)
                            moved += 1
            (cs.put_catalog if is_cat else cs.put_sub)(new, files, drop)
            return 200, {"ok": True, "item": new, "moved": moved}
        if op in ("del_cat", "del_sub"):
            err = cs.delete_catalog(oid) if op == "del_cat" else cs.delete_sub(oid)
            if err:
                return 409, {"ok": False, "error": "Нельзя удалить: %s." % err}
            return 200, {"ok": True}
        return 400, {"ok": False, "error": "Неизвестное действие."}
    except Exception as e:
        log.exception("api catalog")
        return 500, {"ok": False, "error": "Не получилось: %s" % str(e)[:200]}


def api_delete_product(tg_id, pid):
    pid = _s(pid, 80)
    p = cs.get_product(pid)
    if not p:
        return 404, {"ok": False, "error": "Товар не найден."}
    if not _can_edit(tg_id, p):
        return 403, {"ok": False, "error": "Это не ваш товар."}
    try:
        cs.delete_product(pid)
    except Exception as e:
        log.exception("api delete product")
        return 200, {"ok": True, "warn": "Удалено в боте, GitHub ответит позже: %s" % str(e)[:120]}
    try:
        _say(tg_id, "🗑 Товар «%s» удалён из приложения." % _esc(p.get("name")))
    except Exception:
        pass
    return 200, {"ok": True}


def _save(chat, s):
    d = s["d"]
    miss = []
    if not d.get("name"):
        miss.append("название")
    if d.get("price") is None:
        miss.append("цену")
    if not d.get("catId"):
        miss.append("каталог")
    if not s["photos"]:
        miss.append("хотя бы одно фото")
    if miss:
        return _say(chat, "❗ Укажите: %s." % ", ".join(miss), reply_markup=_card_kb(s))
    NEW.pop(chat, None)
    _say(chat, "⏳ Сохраняю в GitHub…")

    def run():
        try:
            pid = s["pid"] or cs.next_id()
            files, paths = {}, []
            for i, ph in enumerate(s["photos"]):
                if "path" in ph:
                    paths.append(ph["path"])
                    continue
                raw = _tg_download(ph["fid"])
                if not raw:
                    return _say(chat, "❌ Не удалось скачать фото №%d из Telegram. Ничего не сохранено, повторите: /menu" % (i + 1))
                path = "%s/%s_i%d_%s.%s" % (cs.IMG_DIR, _safe_id(pid), i, hashlib.sha1(raw).hexdigest()[:10], _sniff(raw) or "jpg")
                files[path] = raw
                paths.append(path)
            old = s.get("old")
            p = dict(old) if old else {}
            p.update({"id": pid, "name": d["name"], "price": d["price"], "oldPrice": d.get("oldPrice"), "optPrice": d.get("optPrice"),
                      "brand": d.get("brand"), "articul": d.get("articul"), "promoLabel": d.get("promoLabel"), "desc": d.get("desc") or "",
                      "characteristics": d.get("chars") or [], "colors": d.get("colors") or [], "sizes": d.get("sizes") or [],
                      "catalogId": d["catId"], "subcatalogId": d.get("subId") or "", "stockQty": d.get("stockQty"),
                      "inStock": (d["stockQty"] > 0) if d.get("stockQty") is not None else bool(d.get("inStock", True)),
                      "images": paths, "thumbs": list(paths), "updatedAt": cs._ts_now()})
            if not old:
                p.update({"sellerId": s["uid"] or "admin", "rating": 5, "ratingCount": 0, "viewCount": 0, "cartCount": 0, "totalSold": 0,
                          "wholesale": None, "sizePrices": None, "imgHashes": [], "createdAt": cs._ts_now()})
            elif [x["path"] for x in s["photos"] if "path" in x] != (old.get("images") or []) or files:
                p["imgHashes"] = []
            drop = [x for x in (old.get("images") or []) + (old.get("thumbs") or []) if x not in paths] if old else []
            cs.put_product(p, files, drop, now=True)
            _after_save(pid, p, old)
            _say(chat, "✅ Товар «%s» %s и опубликован в GitHub.\nНа сайте он появится через 1–3 минуты (каталог: %s)." % (
                _esc(p["name"]), "создан" if not old else "сохранён", _esc(cs.name_of("catalogs", p["catalogId"]))))
        except Exception as e:
            log.exception("save product")
            _say(chat, "❌ Не получилось сохранить: <code>%s</code>\nПопробуйте ещё раз: /menu" % _esc(str(e)[:400]))
    threading.Thread(target=run, name="save-product", daemon=True).start()


# ───────────────────────── список и просмотр товаров ─────────────────────────
def _list(chat, page):
    r, uid = role(chat)
    if not r:
        return
    q = LISTQ.get(chat, "")
    items = cs.search_products(q, seller=None if r == "admin" else uid)
    total = len(items)
    pages = max(1, (total + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    part = items[page * PAGE:(page + 1) * PAGE]
    rows = [[B(("%s · %s" % (p.get("name", "?")[:32], p.get("price", ""))), "pv:%s" % p["id"])] for p in part]
    nav = []
    if page > 0:
        nav.append(B("◀️", "pl:%d" % (page - 1)))
    nav.append(B("%d/%d" % (page + 1, pages), "noop"))
    if page < pages - 1:
        nav.append(B("▶️", "pl:%d" % (page + 1)))
    rows.append(nav)
    rows.append([B("🔎 Поиск", "ps"), B("🆕 Новый", "new"), B("↩️ Меню", "menu")])
    head = "📦 <b>%s</b>: %d" % ("Товары" if r == "admin" else "Мои товары", total) + ((" · поиск: «%s»" % _esc(q)) if q else "")
    _say(chat, head + ("\nПока пусто — нажмите «Новый»." if not total else ""), reply_markup=kb(rows))


def _view(chat, pid):
    p = cs.get_product(pid)
    if not p:
        return _say(chat, "Товар не найден (возможно, удалён).")
    cap = "<b>%s</b>\nЦена: %s%s\nНаличие: %s\nКаталог: %s%s\nID: <code>%s</code>" % (
        _esc(p.get("name")), p.get("price"), (" (было %s)" % p["oldPrice"]) if p.get("oldPrice") else "",
        _stock_text({"stockQty": p.get("stockQty"), "inStock": p.get("inStock") is not False}),
        _esc(cs.name_of("catalogs", p.get("catalogId")) or "—"),
        (" → " + _esc(cs.name_of("subcatalogs", p.get("subcatalogId")))) if p.get("subcatalogId") else "", _esc(pid))
    markup = kb([[B("✏️ Изменить", "ed:%s" % pid), B("📦 Наличие", "qs:%s" % pid)], [B("🗑 Удалить", "dl:%s" % pid), B("↩️ К списку", "pl:0")]])
    img = (p.get("images") or [None])[0]
    sent = None
    if isinstance(img, str) and img.startswith(cs.IMG_DIR + "/") and C["hooks"].get("send_photo"):
        raw = cs.read_repo_file(img)
        if raw:
            sent = C["hooks"]["send_photo"](chat, raw, cap[:1000], markup)
    if not sent:
        _say(chat, cap, reply_markup=markup)


# ───────────────────────── каталоги и подкаталоги (админ) ─────────────────────────
def _cat_menu(chat):
    cats = cs.catalogs()
    rows = [[B("📁 %s" % c.get("name", "")[:40], "cv:%s" % c["id"])] for c in cats]
    rows.append([B("➕ Каталог", "cn"), B("↩️ Меню", "menu")])
    _say(chat, "📁 <b>Каталоги</b>: %d. Подкаталогов: %d." % (len(cats), len(cs.subcatalogs())) + ("" if cats else "\nСоздайте первый каталог."), reply_markup=kb(rows))


def _cat_view(chat, cid):
    c = cs.get_catalog(cid)
    if not c:
        return _say(chat, "Каталог не найден.")
    subs = cs.subcatalogs(cid)
    rows = [[B("└ %s" % s.get("name", "")[:40], "sv:%s" % s["id"])] for s in subs]
    rows.append([B("➕ Подкаталог", "sn:%s" % cid), B("✏️ Имя", "cr:%s" % cid)])
    rows.append([B("🖼 Фото", "ci:%s" % cid), B("🗑 Удалить", "cd:%s" % cid), B("↩️ Назад", "cm")])
    n = sum(1 for p in cs.products() if p.get("catalogId") == cid)
    _say(chat, "📁 <b>%s</b>\nПодкаталогов: %d · товаров: %d" % (_esc(c.get("name")), len(subs), n), reply_markup=kb(rows))


def _sub_view(chat, sid):
    s = cs.get_sub(sid)
    if not s:
        return _say(chat, "Подкаталог не найден.")
    n = sum(1 for p in cs.products() if p.get("subcatalogId") == sid)
    _say(chat, "└ <b>%s</b> (каталог «%s»)\nТоваров: %d" % (_esc(s.get("name")), _esc(cs.name_of("catalogs", s.get("catalogId"))), n),
         reply_markup=kb([[B("✏️ Имя", "sr:%s" % sid), B("🖼 Фото", "si:%s" % sid)], [B("🗑 Удалить", "sd:%s" % sid), B("↩️ Назад", "cv:%s" % s.get("catalogId"))]]))


def _cat_new(chat):
    NEW[chat] = {"kind": "cat", "op": "new_cat", "step": "name"}
    _say(chat, "📁 Название нового каталога?\n\n/cancel — отменить")


def _sub_pick_cat(chat):
    cats = cs.catalogs()
    if not cats:
        return _say(chat, "Сначала создайте каталог: /newcat")
    _say(chat, "В каком каталоге создать подкаталог?", reply_markup=kb([[B(c.get("name", "")[:40], "sn:%s" % c["id"])] for c in cats]))


def _cat_session(chat, op, **kw):
    s = {"kind": "cat", "op": op, "step": "name"}
    s.update(kw)
    NEW[chat] = s
    return s


def _cat_finish(chat, s, photo_fid=None):
    NEW.pop(chat, None)
    files, img = {}, None
    if photo_fid:
        raw = _tg_download(photo_fid)
        if raw:
            img = "%s/%s_%s.%s" % (cs.IMG_DIR, _safe_id(s.get("id") or "n"), hashlib.sha1(raw).hexdigest()[:10], _sniff(raw) or "jpg")
            files[img] = raw
        else:
            _say(chat, "⚠️ Фото скачать не удалось.")
    try:
        op = s["op"]
        if op == "new_cat":
            cs.put_catalog({"id": cs.next_id(), "name": s["name"], "image": img}, files)
            _say(chat, "✅ Каталог «%s» создан и опубликован. Добавить подкаталог: /newsub" % _esc(s["name"]))
        elif op == "new_sub":
            cs.put_sub({"id": cs.next_id(), "name": s["name"], "catalogId": s["cid"], "image": img}, files)
            _say(chat, "✅ Подкаталог «%s» создан." % _esc(s["name"]))
        elif op in ("img_cat", "img_sub"):
            obj = cs.get_catalog(s["id"]) if op == "img_cat" else cs.get_sub(s["id"])
            if not obj or not img:
                return _say(chat, "Не получилось сменить фото.")
            drop = [obj.get("image")] if obj.get("image") else []
            new = dict(obj, image=img)
            (cs.put_catalog if op == "img_cat" else cs.put_sub)(new, files, drop)
            _say(chat, "✅ Фото обновлено.")
    except Exception as e:
        log.exception("cat finish")
        _say(chat, "❌ Не получилось: <code>%s</code>" % _esc(str(e)[:300]))


# ───────────────────────── сообщения внутри сессии ─────────────────────────
def _photo_fid(m):
    if m.get("photo"):
        return m["photo"][-1]["file_id"]
    d = m.get("document") or {}
    if str(d.get("mime_type", "")).startswith("image/"):
        return d["file_id"]
    return None


def on_message(chat, m):
    """Сообщение внутри сессии создания/правки. True — использовано."""
    s = NEW.get(chat)
    if not s:
        return False
    text = (m.get("text") or "").strip()
    step = s["step"]
    if s["kind"] == "search":
        return on_search_message(chat, m)
    if s["kind"] == "cat":
        if step == "name":
            if not text:
                _say(chat, "Напишите название текстом.")
                return True
            op = s["op"]
            if op in ("new_cat", "new_sub"):
                s["name"], s["step"] = text[:80], "image"
                _say(chat, "Фото — отправьте картинку или нажмите «Без фото».", reply_markup=kb([[B("Без фото", "cskip")]]))
            else:  # переименование
                NEW.pop(chat, None)
                obj = cs.get_catalog(s["id"]) if op == "ren_cat" else cs.get_sub(s["id"])
                if obj:
                    (cs.put_catalog if op == "ren_cat" else cs.put_sub)(dict(obj, name=text[:80]))
                    _say(chat, "✅ Переименовано в «%s»." % _esc(text[:80]))
            return True
        if step == "image":
            fid = _photo_fid(m)
            if not fid:
                _say(chat, "Пришлите картинку или нажмите «Без фото».", reply_markup=kb([[B("Без фото", "cskip")]]))
                return True
            _cat_finish(chat, s, fid)
            return True
        return True
    # товар
    if step == "name":
        if not text:
            _say(chat, "Напишите название текстом.")
            return True
        s["d"]["name"] = text[:150]
        _say(chat, "🤖 Подбираю описание, характеристики, каталог и подкаталог…")
        threading.Thread(target=_ai_job, args=(chat, s), daemon=True, name="ai-fill").start()
        s["step"] = "ai"
        return True
    if step == "field":
        if not text:
            _say(chat, "Отправьте значение текстом или нажмите «Назад».")
            return True
        _set_field(chat, s, s["field"], text)
        return True
    if step == "photos":
        fid = _photo_fid(m)
        if not fid:
            _say(chat, "Пришлите фото или нажмите «Готово».", reply_markup=kb([[B("✅ Готово", "back")]]))
            return True
        if len(s["photos"]) >= MAX_PHOTOS:
            _say(chat, "Максимум %d фото. Нажмите «Готово»." % MAX_PHOTOS, reply_markup=kb([[B("✅ Готово", "back")]]))
            return True
        s["photos"].append({"fid": fid})
        _say(chat, "📸 Принято: %d. Ещё фото или «Готово»." % len(s["photos"]), reply_markup=kb([[B("✅ Готово", "back")]]))
        return True
    if step == "ai":
        _say(chat, "Подождите, ИИ ещё работает…")
        return True
    _say(chat, "Выберите действие кнопкой под карточкой или /cancel.")
    return True


# ───────────────────────── кнопки ─────────────────────────
def callback(cb, arg):
    chat = cb["from"]["id"]
    r, uid = role(chat)
    if not r:
        return _answer(cb, "Доступно администратору и продавцам", True)
    parts = arg.split(":")
    act, a1 = parts[0], (parts[1] if len(parts) > 1 else "")
    rest = ":".join(parts[1:])
    admin_only = act in ("imp", "bi", "cm", "cv", "sv", "cn", "sn", "cr", "ci", "cd", "cdy", "sr", "si", "sd", "sdy", "st", "cskip", "cl", "cly")
    if admin_only and r != "admin":
        return _answer(cb, "Только для администратора", True)
    s = NEW.get(chat)

    if act == "noop":
        return _answer(cb)
    if act == "menu":
        _answer(cb)
        return show_menu(chat)
    if act == "bi":
        return _cb_import(cb, rest)
    if act == "imp":
        _answer(cb)
        return _import_help(chat)
    if act == "st":
        _answer(cb)
        return _say(chat, cs.report(_db()))
    if act == "cl":
        _answer(cb)
        if not cs.ready() or not cs.STATE["loaded"]:
            return _say(chat, "❌ GitHub не настроен или недоступен.")
        n = cs.counts()
        return _say(chat, "🗑 <b>Очистить GitHub?</b>\n\nБудет удалено ВСЁ из каталога сайта: товаров <b>%d</b>, каталогов <b>%d</b>, подкаталогов <b>%d</b> и ВСЕ фото товаров.\n"
                          "Клиенты, заказы, чаты и настройки НЕ затрагиваются.\n\nПеред удалением я пришлю файл-копию каталога. После очистки отправьте новый JSON — товары сохранятся заново."
                    % n, reply_markup=kb([[B("✅ Да, удалить всё", "cly")], [B("Отмена", "menu")]]))
    if act == "cly":
        _answer(cb, "Очищаю…")
        threading.Thread(target=_clear_job, args=(chat,), daemon=True).start()
        return
    if act == "new":
        _answer(cb)
        return _new_product(chat)
    if act == "pl":
        _answer(cb)
        if a1 == "0" and not NEW.get(chat):
            pass
        return _list(chat, int(a1 or 0))
    if act == "ps":
        _answer(cb)
        NEW[chat] = {"kind": "search", "step": "search"}
        return _say(chat, "🔎 Введите часть названия, бренда или артикула (или «-», чтобы сбросить поиск).")
    if act == "pv":
        _answer(cb)
        return _view(chat, rest)
    if act in ("ed", "qs", "dl", "dly"):
        p = cs.get_product(rest)
        if not p:
            return _answer(cb, "Товар не найден", True)
        if not _can_edit(chat, p):
            return _answer(cb, "Это не ваш товар", True)
        _answer(cb)
        if act == "ed":
            return _start_edit(chat, rest)
        if act == "qs":
            return _start_edit(chat, rest, quick="stock")
        if act == "dl":
            return _say(chat, "Удалить товар «%s»? Это нельзя отменить." % _esc(p.get("name")),
                        reply_markup=kb([[B("🗑 Да, удалить", "dly:%s" % rest), B("Нет", "pv:%s" % rest)]]))
        _clear_buttons(cb)
        try:
            cs.delete_product(rest)
            _say(chat, "🗑 Товар «%s» удалён. С сайта пропадёт через 1–3 минуты." % _esc(p.get("name")))
        except Exception as e:
            _say(chat, "❌ Не получилось: <code>%s</code>" % _esc(str(e)[:300]))
        return

    # --- каталоги (админ) ---
    if act == "cm":
        _answer(cb)
        return _cat_menu(chat)
    if act == "cv":
        _answer(cb)
        return _cat_view(chat, rest)
    if act == "sv":
        _answer(cb)
        return _sub_view(chat, rest)
    if act == "cn":
        _answer(cb)
        return _cat_new(chat)
    if act == "sn":
        _answer(cb)
        if not cs.get_catalog(rest):
            return _say(chat, "Каталог не найден.")
        _cat_session(chat, "new_sub", cid=rest)
        return _say(chat, "Название нового подкаталога в «%s»?\n\n/cancel — отменить" % _esc(cs.name_of("catalogs", rest)))
    if act in ("cr", "sr"):
        _answer(cb)
        _cat_session(chat, "ren_cat" if act == "cr" else "ren_sub", id=rest)
        return _say(chat, "Новое название?\n\n/cancel — отменить")
    if act in ("ci", "si"):
        _answer(cb)
        s2 = _cat_session(chat, "img_cat" if act == "ci" else "img_sub", id=rest)
        s2["step"] = "image"
        return _say(chat, "Отправьте новое фото.", reply_markup=kb([[B("Отмена", "no")]]))
    if act in ("cd", "sd"):
        _answer(cb)
        return _say(chat, "Удалить %s? Удалить можно только пустой." % ("каталог" if act == "cd" else "подкаталог"),
                    reply_markup=kb([[B("🗑 Да", ("cdy:" if act == "cd" else "sdy:") + rest), B("Нет", "cm")]]))
    if act in ("cdy", "sdy"):
        _clear_buttons(cb)
        err = cs.delete_catalog(rest) if act == "cdy" else cs.delete_sub(rest)
        _answer(cb, err or "Удалено", bool(err))
        return _say(chat, ("❌ Нельзя удалить: %s." % err) if err else "🗑 Удалено.")
    if act == "cskip":
        _answer(cb)
        if s and s.get("kind") == "cat" and s.get("step") == "image":
            return _cat_finish(chat, s)
        return
    if act == "no":
        _answer(cb, "Отменено")
        _clear_buttons(cb)
        NEW.pop(chat, None)
        return _say(chat, "Отменено.")

    # --- карточка товара ---
    if not s or s.get("kind") != "prod":
        _answer(cb, "Сессия закрыта — начните заново: /menu", True)
        return _clear_buttons(cb)
    if act == "f":
        _answer(cb)
        return _ask_field(chat, s, a1)
    if act == "back":
        _answer(cb)
        _clear_buttons(cb)
        if s.get("quick"):
            return _say(chat, "Отменено.") if NEW.pop(chat, None) is not None else None
        return _card(chat, s)
    if act == "pdel":
        _answer(cb, "Фото удалены")
        s["photos"] = []
        return _say(chat, "Фото удалены. Отправьте новые или нажмите «Готово».", reply_markup=kb([[B("✅ Готово", "back")]]))
    if act == "sk":
        _answer(cb)
        _clear_buttons(cb)
        if a1 == "in":
            s["d"]["stockQty"], s["d"]["inStock"] = None, True
        else:
            s["d"]["stockQty"], s["d"]["inStock"] = None, False
        return _save(chat, s) if s.get("quick") else _card(chat, s)
    if act == "c":
        try:
            c = s["opts"][int(a1)]
        except Exception:
            return _answer(cb, "Устарело", True)
        _answer(cb)
        _clear_buttons(cb)
        s["d"]["catId"], s["d"]["subId"] = c["id"], ""
        subs = cs.subcatalogs(c["id"])
        if not subs:
            return _card(chat, s)
        s["opts"], s["step"] = subs, "sub"
        rows = [[B(x.get("name", "")[:40], "u:%d" % i)] for i, x in enumerate(subs)]
        rows.append([B("Без подкаталога", "u:-")])
        return _say(chat, "Подкаталог?", reply_markup=kb(rows))
    if act == "u":
        _answer(cb)
        _clear_buttons(cb)
        if a1 != "-":
            try:
                s["d"]["subId"] = s["opts"][int(a1)]["id"]
            except Exception:
                return _answer(cb, "Устарело", True)
        return _card(chat, s)
    if act == "ai":
        if not s["d"].get("name"):
            return _answer(cb, "Сначала название", True)
        _answer(cb, "Спрашиваю ИИ…")
        s["step"] = "ai"
        return threading.Thread(target=_ai_job, args=(chat, s, False), daemon=True, name="ai-fill").start()
    if act == "save":
        _answer(cb)
        _clear_buttons(cb)
        return _save(chat, s)
    _answer(cb)


def on_search_message(chat, m):
    """Ввод строки поиска (сессия search). True — использовано."""
    s = NEW.get(chat)
    if not s or s.get("kind") != "search":
        return False
    NEW.pop(chat, None)
    t = (m.get("text") or "").strip()
    LISTQ[chat] = "" if t in ("-", "—") else t
    _list(chat, 0)
    return True
