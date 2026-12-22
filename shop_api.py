# -*- coding: utf-8 -*-
"""
KORVON.SHOP — API магазина внутри бота (клиенты и заказы БЕЗ Firebase).

• Регистрация клиента через Telegram Mini App: аккаунт привязывается к telegram_id (подпись initData проверяется по токену бота).
• Заказы: клиент оформляет в мини-аппе → бот пишет клиенту «принят, ожидание» → админу уходит карточка с фото товаров
  и кнопкой «Принят» → «Отправлено» → клиент нажимает «Получил / Не получил».
• Хранение: SQLite на диске бота + резервная копия в ПРИВАТНЫЙ репозиторий GitHub (data/users.json, data/orders-ГГГГ-ММ.json).
  Если диск хостинга очистился, при старте всё восстанавливается из GitHub.
• Каталог, цены и остатки берутся из catalog_sync (GitHub). Цены клиента НЕ принимаются на веру — считаются здесь.

Переменные окружения:
  SHOP_REPO    приватный репозиторий для данных: owner/repo   (ОБЯЗАТЕЛЬНО для резервной копии; репозиторий должен быть private)
  SHOP_TOKEN   токен GitHub с правом Contents: Read and write на SHOP_REPO (если не задан — берётся GH_TOKEN)
  SHOP_BRANCH  ветка (по умолчанию main)
  DATA_DIR     папка для базы (по умолчанию ./data рядом с ботом; на хостинге укажите постоянный том)
"""
import base64, hashlib, hmac, json, logging, os, re, secrets, sqlite3, threading, time, urllib.parse
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger("shop")
HERE = os.path.dirname(os.path.abspath(__file__))
TZ = timezone(timedelta(hours=5))  # Таджикистан

_FILE = {}
try:
    with open(os.path.join(HERE, "catalog_config.json"), encoding="utf-8") as _f:
        _FILE = json.load(_f)
except Exception:
    pass


def _c(name, default=""):
    return str(os.environ.get(name) or _FILE.get(name) or default).strip()


SHOP_REPO = _c("SHOP_REPO")
SHOP_TOKEN = _c("SHOP_TOKEN") or _c("GH_TOKEN")
SHOP_BRANCH = _c("SHOP_BRANCH", "main")
DATA_DIR = _c("DATA_DIR") or os.path.join(HERE, "data")
BACKUP_EVERY = 30       # сек: изменения копируются в GitHub не чаще
INITDATA_MAX_AGE = 3 * 86400
TOKEN_TTL = 30 * 86400
CUR = os.environ.get("CURRENCY", "TJS")

ST_NEW, ST_ACC, ST_SENT, ST_DONE, ST_NOGOT, ST_CANCEL = "new", "accepted", "shipped", "done", "not_received", "canceled"
ST_PAY = "awaiting_payment"      # заказ «под заказ» создан, ждём оплату и чек
PAY_CARD = _c("PAY_CARD", "4444 8888 1227 1025")
PAY_PHONES = [("+992 978117811", "DC city"), ("+992 978117811", "Alif Mobi")]
SHIP_NAME = {"air": "Авиа", "truck": "Грузовик"}
SHIP_ICON = {"air": "✈️", "truck": "🚚"}
ST_NAME = {ST_PAY: "💳 Ожидает оплаты", ST_NEW: "⏳ Ожидание подтверждения", ST_ACC: "✅ Принят, собираем заказ", ST_SENT: "🚚 Товар в пути",
           ST_DONE: "🎉 Получен, заказ закрыт", ST_NOGOT: "⚠️ Клиент не получил товар", ST_CANCEL: "❌ Отменён"}

_L = threading.RLock()
_conn = None
_X = {}                     # зависимости от бота: tg, say, esc, admin_ids, token, notify, db
_DIRTY = set()
_SHA = {}
_ST = {"ok_at": 0, "err": "", "commits": 0, "private": None, "restored": 0}
_SELLER_CHAT = {}
_RATE = {}


# ═════════════════════════ хранилище ═════════════════════════
def _open():
    global _conn
    os.makedirs(DATA_DIR, exist_ok=True)
    _conn = sqlite3.connect(os.path.join(DATA_DIR, "shop.db"), check_same_thread=False, timeout=30)
    _conn.row_factory = sqlite3.Row
    _conn.executescript("""
    CREATE TABLE IF NOT EXISTS users(tg_id INTEGER PRIMARY KEY, login TEXT UNIQUE COLLATE NOCASE, salt TEXT, ph TEXT,
        fio TEXT, phone TEXT, address TEXT, tg_name TEXT, username TEXT, created INTEGER, updated INTEGER);
    CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, tg_id INTEGER, status TEXT, created INTEGER, updated INTEGER, data TEXT);
    CREATE INDEX IF NOT EXISTS ix_orders_tg ON orders(tg_id);
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS chatlog(id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, who TEXT, oid TEXT, text TEXT, created INTEGER);
    CREATE INDEX IF NOT EXISTS ix_chatlog_tg ON chatlog(tg_id, id);
    """)
    try:
        _conn.execute("ALTER TABLE users ADD COLUMN notify INTEGER DEFAULT 0")   # подписка на новинки
    except Exception:
        pass
    _conn.commit()


def _q(sql, args=(), one=False, commit=False):
    with _L:
        cur = _conn.execute(sql, args)
        if commit:
            _conn.commit()
        return (cur.fetchone() if one else cur.fetchall()) if not commit else cur


def _month(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m")


def _next_seq():
    with _L:
        r = _q("SELECT v FROM meta WHERE k='seq'", one=True)
        n = int(r["v"]) + 1 if r else 1001
        _q("INSERT OR REPLACE INTO meta(k,v) VALUES('seq',?)", (str(n),), commit=True)
        _DIRTY.add("meta")
        return n


def _row_user(r):
    return None if not r else dict(r)


def user_by_tg(tg_id):
    return _row_user(_q("SELECT * FROM users WHERE tg_id=?", (tg_id,), one=True))


def user_by_login(login):
    return _row_user(_q("SELECT * FROM users WHERE login=?", (login,), one=True))


def _public_user(u):
    return {"tg_id": u["tg_id"], "docId": "tg%s" % u["tg_id"], "login": u["login"] or "", "hasPassword": bool(u["ph"]), "fio": u["fio"] or u["tg_name"] or "",
            "phone": u["phone"] or "", "fullPhone": u["phone"] or "", "address": u["address"] or "", "role": "client",
            "username": u["username"] or "", "bonusBalance": 0, "viaApi": True,
            "notify": bool(u["notify"]) if "notify" in u.keys() else False}


def _hash(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 120000).hex()


def get_order(oid):
    r = _q("SELECT * FROM orders WHERE id=?", (str(oid),), one=True)
    if not r:
        return None
    o = json.loads(r["data"])
    o["id"], o["tg_id"], o["status"], o["created"], o["updated"] = r["id"], r["tg_id"], r["status"], r["created"], r["updated"]
    return o


def save_order(o, new=False):
    data = {k: v for k, v in o.items() if k not in ("id", "tg_id", "status", "created", "updated")}
    now = int(time.time())
    o["updated"] = now
    with _L:
        if new:
            _q("INSERT INTO orders(id,tg_id,status,created,updated,data) VALUES(?,?,?,?,?,?)",
               (o["id"], o["tg_id"], o["status"], o["created"], now, json.dumps(data, ensure_ascii=False)), commit=True)
        else:
            _q("UPDATE orders SET tg_id=?, status=?, updated=?, data=? WHERE id=?",
               (o.get("tg_id") or 0, o["status"], now, json.dumps(data, ensure_ascii=False), o["id"]), commit=True)
        _DIRTY.add("orders:" + _month(o["created"]))


# ═════════════════════════ подпись Telegram и сессии ═════════════════════════
def _secret():
    return hashlib.sha256(b"korvon-shop-session:" + _X["token"].encode()).digest()


def make_token(tg_id):
    exp = int(time.time()) + TOKEN_TTL
    pay = "%s.%s" % (tg_id, exp)
    return pay + "." + hmac.new(_secret(), pay.encode(), hashlib.sha256).hexdigest()[:40]


def check_token(tok):
    try:
        tg_id, exp, sig = tok.split(".")
        pay = "%s.%s" % (tg_id, exp)
        if not hmac.compare_digest(sig, hmac.new(_secret(), pay.encode(), hashlib.sha256).hexdigest()[:40]):
            return None
        return int(tg_id) if int(exp) > time.time() else None
    except Exception:
        return None


def parse_init(init):
    """Проверяет подпись Telegram Mini App. Возвращает dict пользователя Telegram или None."""
    try:
        d = dict(urllib.parse.parse_qsl(init or "", keep_blank_values=True))
        h = d.pop("hash", None)
        chk = "\n".join("%s=%s" % (k, d[k]) for k in sorted(d))
        key = hmac.new(b"WebAppData", _X["token"].encode(), hashlib.sha256).digest()
        if not h or not hmac.compare_digest(hmac.new(key, chk.encode(), hashlib.sha256).hexdigest(), h):
            return None
        if time.time() - int(d.get("auth_date", 0)) > INITDATA_MAX_AGE:
            return None
        return json.loads(d["user"])
    except Exception:
        return None


def _auth(headers):
    """(tg_user | None, tg_id | None). tg_user есть только при входе из Telegram."""
    a = headers.get("Authorization", "") or ""
    if a.startswith("tma "):
        u = parse_init(a[4:])
        return (u, u["id"]) if u else (None, None)
    if a.startswith("Bearer "):
        return None, check_token(a[7:])
    return None, None


def _limited(key, n, per):
    now = time.time()
    arr = [t for t in _RATE.get(key, []) if now - t < per]
    if len(arr) >= n:
        _RATE[key] = arr
        return True
    arr.append(now)
    _RATE[key] = arr
    return False


# ═════════════════════════ Telegram ═════════════════════════
def _tg(method, **p):
    return _X["tg"](method, **p)


def _say(chat, text, markup=None):
    kw = {"reply_markup": markup} if markup else {}
    return _X["say"](chat, text, **kw)


def _kb(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]} if rows else None


def _money(n):
    try:
        return ("%.2f" % float(n)).rstrip("0").rstrip(".") + " " + CUR
    except Exception:
        return "%s %s" % (n, CUR)


def _items_text(o):
    esc = _X["esc"]
    lines = []
    for it in o["items"]:
        var = ", ".join(x for x in (("размер " + it["size"]) if it.get("size") else "", ("цвет " + it["color"]) if it.get("color") else "") if x)
        if it.get("preorder"):
            lines.append("• 📦 %s%s — %s пач. × %s шт. = %s шт. (1 шт. — %s, пачка — %s) — %s" % (
                esc(it["name"]), (" (%s)" % esc(var)) if var else "", it["qty"], it.get("packQty"),
                int(it["qty"]) * int(it.get("packQty") or 0), _money(it.get("unitPrice")), _money(it["price"]), _money(it["price"] * it["qty"])))
            continue
        lines.append("• %s%s ×%s — %s" % (esc(it["name"]), (" (%s)" % esc(var)) if var else "", it["qty"], _money(it["price"] * it["qty"])))
    if any(it.get("preorder") for it in o["items"]):
        lines.append("\n🚛 <i>Под заказ: доставка из Москвы в Таджикистан.</i>")
    return "\n".join(lines)


def _ship_text(o):
    sh = o.get("shipping")
    if not sh:
        return ""
    return "\n%s Доставка: <b>%s</b> — %s%s%s" % (SHIP_ICON.get(sh.get("method"), "🚚"), sh.get("label") or "", _money(sh.get("cost") or 0),
                                                (" (%s кг)" % ("%g" % sh["kg"])) if sh.get("kg") else "",
                                                (", срок: %s" % _X["esc"](sh["term"])) if sh.get("term") else "")


def _pay_text(o):
    return ("💳 <b>Оплата заказа №%s</b>\n\nК оплате: <b>%s</b>\n\nПеревод по номеру карты:\n<code>%s</code>\n\n"
            "Перевод по номеру телефона:\n%s\n\nПосле оплаты, пожалуйста, отправьте чек (фото или файл) сюда, в этот чат." % (
                o["id"], _money(o["total"]), PAY_CARD, "\n".join("<code>%s</code> — %s" % (ph, nm) for ph, nm in PAY_PHONES)))


def client_text(o):
    esc = _X["esc"]
    st = o["status"]
    head = {ST_PAY: "🧾 <b>Ваш заказ №%s оформлен.</b>\nСтатус: 💳 ожидает оплаты\n\n⚠️ Оплатите заказ: без оплаты заказ не принимается.",
            ST_NEW: "✅ <b>Ваш заказ №%s принят.</b>\nСтатус: ⏳ ожидание подтверждения",
            ST_ACC: "✅ <b>Ваш заказ №%s принят!</b>\nМы уже собираем ваш заказ",
            ST_SENT: "🚚 <b>Заказ №%s: ваш товар в дороге.</b>\nКогда получите — нажмите «Получил»",
            ST_DONE: "🎉 <b>Заказ №%s получен.</b>\nСпасибо за покупку в KORVON.SHOP!",
            ST_NOGOT: "⚠️ <b>Заказ №%s: вы отметили, что товар не получен.</b>\nМы уже связываемся с вами",
            ST_CANCEL: "❌ <b>Заказ №%s отменён.</b>%s"}[st]
    head = head % ((o["id"], "\n" + esc(o.get("cancelReason") or "")) if st == ST_CANCEL else (o["id"],))
    txt = "%s\n\n%s\n\n💰 Итого: <b>%s</b>\n📍 %s" % (head, _items_text(o) + _ship_text(o), _money(o["total"]),
                                                       esc(o.get("address") or ("Самовывоз" if o.get("receive") == "pickup" else "—")))
    if _reg_row(o):
        txt += "\n\n👇 <b>Зарегистрируйтесь в приложении</b>, чтобы видеть статус своих заказов."
    return txt


def _reg_row(o):
    """Кнопка «Регистрация» (мини-апп на экране «Привязать»), пока этот Telegram ещё не привязан к аккаунту."""
    site = _site_url()
    if not o.get("tg_id") or user_by_tg(o["tg_id"]) or not site.lower().startswith("https://"):
        return None
    return [{"text": "📝 Регистрация — смотреть статус заказов", "web_app": {"url": site + "/?reg=1"}}]


def client_markup(o):
    mk = _client_markup_base(o)
    row = _reg_row(o)
    if row:
        mk = mk or {"inline_keyboard": []}
        mk["inline_keyboard"] = list(mk["inline_keyboard"]) + [row]
    return mk


def _client_markup_base(o):
    if o["status"] == ST_PAY:
        return _kb([[("💳 Оплатить", "so:pay:%s" % o["id"])], [("Отменить заказ", "so:ccl:%s" % o["id"])]])
    if o["status"] == ST_NEW and o.get("paidAt"):
        return None                                  # оплаченный заказ клиент сам не отменяет
    if o["status"] in (ST_SENT, ST_NOGOT):
        return _kb([[("✅ Получил", "so:got:%s" % o["id"]), ("❌ Не получил", "so:nog:%s" % o["id"])]])
    if o["status"] == ST_NEW:
        return _kb([[("Отменить заказ", "so:ccl:%s" % o["id"])]])
    return None


def admin_text(o):
    esc = _X["esc"]
    recv = "🏬 Самовывоз" if o.get("receive") == "pickup" else "🛵 Доставка"
    t = ("🛍 <b>Заказ №%s</b>\n👤 %s\n📞 %s\n📍 %s\n%s\n" % (o["id"], esc(o["name"]), esc(o["phone"]), esc(o.get("address") or "—"), recv))
    if o.get("note"):
        t += "💬 %s\n" % esc(o["note"])
    if not o.get("tg_id"):
        t += "⚠️ Клиент без Telegram (заказ с сайта) — свяжитесь по телефону\n"
    if o.get("paidAt"):
        t += "💳 Оплачено, чек получен\n"
    t += "🕒 %s\n\n%s\n\n💰 Итого: <b>%s</b>\n\nСтатус: <b>%s</b>" % (
        datetime.fromtimestamp(o["created"], TZ).strftime("%d.%m.%Y %H:%M"), _items_text(o) + _ship_text(o), _money(o["total"]), ST_NAME[o["status"]])
    return t


def admin_markup(o):
    i = o["id"]
    talk = [("💬 Написать клиенту", "crx:msg:%s" % i)]
    if o["status"] == ST_NEW:
        return _kb([[("✅ Принят", "so:acc:%s" % i), ("❌ Отказать", "so:adc:%s" % i)], talk])
    if o["status"] == ST_ACC:
        return _kb([[("🚚 Отправлено", "so:snt:%s" % i), ("❌ Отменить", "so:adc:%s" % i)], talk])
    if o["status"] == ST_NOGOT:
        return _kb([[("🚚 Отправлено снова", "so:snt:%s" % i)], talk])
    return _kb([talk])


def _photo_bytes(it):
    try:
        import catalog_sync
        img = it.get("img")
        if isinstance(img, str) and img.startswith("catalog/img/"):
            return catalog_sync.read_repo_file(img)
        if isinstance(img, str) and img.startswith("data:") and "," in img:
            return base64.b64decode(img.split(",", 1)[1])
    except Exception:
        log.exception("photo")
    return None


def _send_album(chat, o):
    photos = []
    for it in o["items"][:10]:
        b = _photo_bytes(it)
        if b:
            photos.append((it, b))
    if not photos:
        return
    try:
        media, files = [], {}
        for i, (it, b) in enumerate(photos):
            media.append({"type": "photo", "media": "attach://f%d" % i,
                          "caption": (("%s — %s пач. по %s шт. (пачка %s)" % (it["name"], it["qty"], it.get("packQty"), _money(it["price"]))) if it.get("preorder") else ("%s ×%s — %s" % (it["name"], it["qty"], _money(it["price"]))))[:200]})
            files["f%d" % i] = ("p%d.jpg" % i, b)
        try:
            import wa_channel as _wa
            if _wa.is_wa(chat):      # клиенту/админу в WhatsApp — фото по одному (альбомов там нет)
                for m_, (it_, b_) in zip(media, photos):
                    _wa.send_photo_bytes(chat, b_, m_["caption"])
                return
        except ImportError:
            pass
        if len(photos) == 1:
            requests.post("https://api.telegram.org/bot%s/sendPhoto" % _X["token"],
                          data={"chat_id": chat, "caption": media[0]["caption"]}, files={"photo": files["f0"]}, timeout=60)
        else:
            requests.post("https://api.telegram.org/bot%s/sendMediaGroup" % _X["token"],
                          data={"chat_id": chat, "media": json.dumps(media, ensure_ascii=False)}, files=files, timeout=90)
    except Exception as e:
        log.warning("album: %s", e)


def seller_chats(o):
    """{chat_id: все_ли_товары_этого_продавца}. Чат продавца берём из users/<id>.telegramChatId (кэш 10 мин)."""
    res = {}
    db = _X.get("db")
    if not db:
        return res
    by = {}
    for it in o["items"]:
        sid = it.get("sellerId")
        if sid and sid != "admin":
            by.setdefault(sid, 0)
            by[sid] += 1
    for sid, cnt in by.items():
        c = _SELLER_CHAT.get(sid)
        if not c or time.time() - c[0] > 600:
            chat = None
            try:
                d = db.collection("users").document(sid).get()
                v = (d.to_dict() or {}).get("telegramChatId") if d.exists else None
                chat = int(v) if v else None
            except Exception:
                log.exception("seller chat")
            c = _SELLER_CHAT[sid] = (time.time(), chat)
        if c[1]:
            res[c[1]] = (cnt == len(o["items"]))
    return res


def _recipients(o):
    """chat_id -> может ли управлять (кнопки)."""
    r = {a: True for a in _X["admin_ids"]()}
    for chat, full in seller_chats(o).items():
        r.setdefault(chat, full)
    return r


def _can_manage(chat, o):
    return bool(_recipients(o).get(chat))


def _refresh_client(o, resend=True):
    """Один актуальный статус у клиента: старое сообщение удаляем, присылаем новое (приходит уведомление)."""
    if not o.get("tg_id"):
        return False
    cm = o.get("clientMsg")
    if cm and resend:
        _tg("deleteMessage", chat_id=o["tg_id"], message_id=cm)
    kw = {"reply_markup": client_markup(o)} if client_markup(o) else {}
    r = _X["say"](o["tg_id"], client_text(o), **kw)
    o["clientMsg"] = (r or {}).get("message_id") if r else None
    return bool(r)


def _refresh_admins(o):
    msgs = o.setdefault("adminMsgs", {})
    for chat, mid in list(msgs.items()):
        mk = admin_markup(o) if _can_manage(int(chat), o) else None
        _tg("editMessageText", chat_id=int(chat), message_id=mid, text=admin_text(o), parse_mode="HTML",
            disable_web_page_preview=True, reply_markup=mk or {"inline_keyboard": []})


def _notify_new(o):
    rec = _recipients(o)
    msgs = o.setdefault("adminMsgs", {})
    for chat, manage in rec.items():
        _send_album(chat, o)
        mk = admin_markup(o) if manage else None
        kw = {"reply_markup": mk} if mk else {}
        r = _X["say"](chat, admin_text(o), **kw)
        if r:
            msgs[str(chat)] = r["message_id"]


# ═════════════════════════ заказы: действия ═════════════════════════
def _stock(o, sign):
    try:
        import catalog_sync
        day = datetime.fromtimestamp(o["created"], TZ).strftime("%Y-%m-%d")
        for it in o["items"]:
            if it.get("preorder"):
                continue
            catalog_sync.apply_stock(it["productId"], sign * int(it["qty"]), day)
    except Exception:
        log.exception("stock")


def _preorder(p):
    """Настройки «под заказ» или None. Продажа только пачками: qty в корзине = число пачек."""
    po = (p or {}).get("preorder")
    if isinstance(po, dict) and po.get("enabled"):
        try:
            unit, pack = float(po.get("unitPrice") or 0), int(po.get("packQty") or 0)
        except Exception:
            return None
        if unit > 0 and pack >= 1:
            try:
                wt = float(po.get("packWeight") or 0)
            except Exception:
                wt = 0.0
            return {"unit": unit, "pack": pack, "packPrice": round(unit * pack, 2), "weight": wt}
    return None


def _price(p, size):
    po = _preorder(p)
    if po:
        return po["packPrice"]                      # цена за пачку
    sp = p.get("sizePrices")
    if size and isinstance(sp, dict) and sp.get(size) not in (None, "", 0):
        return float(sp[size])
    return float(p.get("price") or 0)


def create_order(tg_id, body):
    """tg_id=0 — гость с сайта/приложения без Telegram: заказ получает claim-токен и привязывается к чату, когда клиент откроет бота."""
    import catalog_sync
    u = user_by_tg(tg_id) if tg_id else None
    raw = body.get("items") or []
    if not isinstance(raw, list) or not raw or len(raw) > 40:
        return 400, {"ok": False, "error": "Корзина пуста"}
    items, need = [], {}
    for r in raw:
        p = catalog_sync.get_product(str(r.get("productId")))
        qty = int(r.get("qty") or 0)
        if not p or qty < 1 or qty > 99 or p.get("active") is False or p.get("hidden"):
            return 400, {"ok": False, "error": "Товар недоступен: %s" % (p.get("name") if p else r.get("productId"))}
        size, color = (r.get("size") or None), (r.get("color") or None)
        if size and p.get("sizes") and size not in p["sizes"]:
            size = None
        if color and p.get("colors") and color not in p["colors"]:
            color = None
        pid = str(r["productId"])
        need[pid] = need.get(pid, 0) + qty
        img = (p.get("images") or [None])[0]
        it = {"productId": pid, "name": p.get("name") or pid, "price": _price(p, size), "qty": qty, "size": size,
              "color": color, "sellerId": p.get("sellerId") or "admin", "img": img if isinstance(img, str) else None}
        po = _preorder(p)
        if po:      # цена позиции = цена пачки, qty = число пачек
            it.update(preorder=True, unitPrice=po["unit"], packQty=po["pack"])
        items.append(it)
    for pid, q in need.items():
        p = catalog_sync.get_product(pid)
        if _preorder(p):
            continue            # под заказ — остатков нет
        if p.get("stockQty") is not None and int(p.get("stockQty") or 0) < q:
            return 409, {"ok": False, "error": "Недостаточно товара: %s (доступно %s)" % (p.get("name"), int(p.get("stockQty") or 0))}
    name = (body.get("name") or (u or {}).get("fio") or "").strip()[:80]
    phone = (body.get("phone") or (u or {}).get("phone") or "").strip()[:30]
    receive = "pickup" if body.get("receive") == "pickup" else "delivery"
    address = (body.get("address") or (u or {}).get("address") or "").strip()[:300]
    if len(name) < 3:
        return 400, {"ok": False, "error": "Укажите ФИО"}
    if len(re.sub(r"\D", "", phone)) < 9:
        return 400, {"ok": False, "error": "Укажите номер телефона"}
    if receive == "delivery" and len(address) < 5:
        return 400, {"ok": False, "error": "Укажите адрес для получения"}
    ship = None
    if any(i.get("preorder") for i in items):       # под заказ: обязателен способ доставки (авиа / грузовик)
        mth = body.get("shipMethod")
        if mth not in SHIP_NAME:
            return 400, {"ok": False, "error": "Выберите способ доставки: авиа или грузовик"}
        cost, terms, kg_total = 0.0, [], 0.0
        for i in items:
            if not i.get("preorder"):
                continue
            pp = catalog_sync.get_product(i["productId"])
            s_ = (((pp.get("preorder") or {}).get("ship")) or {}).get(mth)
            if not isinstance(s_, dict) or s_.get("price") is None:
                return 400, {"ok": False, "error": "Для товара «%s» нет доставки способом «%s»" % (i["name"], SHIP_NAME[mth])}
            wt = (_preorder(pp) or {}).get("weight") or 0
            if wt <= 0:
                return 400, {"ok": False, "error": "У товара «%s» не указан вес пачки — напишите в магазин" % i["name"]}
            kg = max(1.0, wt * i["qty"])                    # меньше 1 кг считается как 1 кг
            kg_total += kg
            cost += float(s_["price"]) * kg                 # цена за 1 кг × оплачиваемые кг
            tm = str(s_.get("term") or "").strip()
            if tm and tm not in terms:
                terms.append(tm)
        ship = {"method": mth, "label": SHIP_NAME[mth], "cost": round(cost, 2), "term": " / ".join(terms), "kg": round(kg_total, 3)}
    inst = None
    if body.get("payMethod") == "installment":     # рассрочка Alif: наценка по сроку считается здесь, не на сайте
        if ship:
            return 400, {"ok": False, "error": "Рассрочка недоступна для товаров под заказ"}
        inst = _cr_quote(sum(i["price"] * i["qty"] for i in items), str(body.get("term") or ""))
        if not inst:
            return 400, {"ok": False, "error": "Выберите срок рассрочки: 3, 6 или 12 месяцев"}
    total = round(sum(i["price"] * i["qty"] for i in items) + (ship["cost"] if ship else 0) + (inst["markup"] if inst else 0), 2)
    now = int(time.time())
    st0 = ST_PAY if ship else ST_NEW
    o = {"id": str(_next_seq()), "tg_id": tg_id or 0, "status": st0, "created": now, "items": items, "total": total, "name": name, "shipping": ship,
         "phone": phone, "address": address if receive == "delivery" else "", "receive": receive, "note": (body.get("note") or "")[:300],
         "payMethod": ("transfer" if ship else ("installment" if inst else (body.get("payMethod") or "cod"))), "history": [[st0, now, "client"]]}
    if inst:
        o["installment"] = inst
    if not tg_id:
        o["claim"] = secrets.token_urlsafe(9)
    _stock(o, +1)
    save_order(o, new=True)
    res = {"ok": True}
    if u:       # пустые телефон/адрес профиля заполняем из заказа (потом их можно изменить в настройках)
        upd = {}
        if not u["phone"]:
            upd["phone"] = phone
        if not u["address"] and receive == "delivery":
            upd["address"] = address
        if upd:
            _q("UPDATE users SET %s, updated=? WHERE tg_id=?" % ",".join("%s=?" % k for k in upd),
               list(upd.values()) + [int(time.time()), tg_id], commit=True)
            _DIRTY.add("users")
            res["user"] = _public_user(user_by_tg(tg_id))
    threading.Thread(target=_after_create, args=(o["id"],), daemon=True).start()
    pub = _public_order(o)
    if o.get("claim"):
        bot = (_X["bot_username"]() or "").lstrip("@")
        if bot:
            pub["claimUrl"] = "https://t.me/%s?start=c_%s" % (bot, o["claim"])
            pub["claimTg"] = "tg://resolve?domain=%s&start=c_%s" % (bot, o["claim"])
    res["order"] = pub
    return 200, res


def _after_create(oid):
    try:
        o = get_order(oid)
        reach = _refresh_client(o, resend=False)
        if o["status"] != ST_PAY:           # оплаты нет — админу заказ не уходит, пока клиент не пришлёт чек
            _notify_new(o)
        if o.get("installment") and o.get("tg_id"):
            _cr_intro(o["tg_id"], o)
        o["botReachable"] = bool(reach)
        save_order(o)
    except Exception:
        log.exception("after_create")
        try:
            _X["notify"]("Заказ №%s сохранён, но уведомления не отправились — проверьте его в боте." % oid, key="ord" + oid)
        except Exception:
            pass


def _public_order(o):
    return {"id": o["id"], "status": o["status"], "statusText": ST_NAME[o["status"]], "created": o["created"], "total": o["total"],
            "items": [{k: i.get(k) for k in ("productId", "name", "price", "qty", "size", "color", "img", "preorder", "unitPrice", "packQty")} for i in o["items"]],
            "address": o.get("address"), "receive": o.get("receive"), "history": o.get("history", []),
            "shipping": o.get("shipping"), "installment": o.get("installment"), "creditStatus": o.get("creditStatus"), "needsPay": o["status"] == ST_PAY, "paid": bool(o.get("paidAt")),
            "botUrl": ("https://t.me/%s" % _X["bot_username"]()) if _X["bot_username"]() else "",
            "canCancel": o["status"] == ST_PAY or (o["status"] == ST_NEW and not o.get("paidAt")), "canConfirm": o["status"] in (ST_SENT, ST_NOGOT),
            "warranty": bool(o.get("warrantyPdf")), "warrantyAt": o.get("warrantyAt")}


def set_status(oid, new, by, reason=None):
    """Единая точка смены статуса. Возвращает (ok, order|сообщение)."""
    with _L:
        o = get_order(oid)
        if not o:
            return False, "Заказ не найден"
        cur = o["status"]
        ok = {ST_NEW: (ST_PAY,), ST_ACC: (ST_NEW,), ST_SENT: (ST_ACC, ST_NOGOT), ST_DONE: (ST_SENT, ST_NOGOT), ST_NOGOT: (ST_SENT, ST_NOGOT),
              ST_CANCEL: (ST_PAY, ST_NEW, ST_ACC)}.get(new, ())
        if cur not in ok:
            return False, "Статус уже изменён: %s" % ST_NAME[cur]
        if new == ST_NOGOT and cur == ST_NOGOT:
            return False, "Вы уже сообщили, что не получили заказ"
        if new == ST_CANCEL and by == "client" and o.get("paidAt"):
            return False, "Заказ уже оплачен — для отмены свяжитесь с магазином"
        o["status"] = new
        o.setdefault("history", []).append([new, int(time.time()), by])
        if new == ST_CANCEL:
            o["cancelReason"] = reason or ""
        save_order(o)
    if new == ST_CANCEL:
        _stock(o, -1)
        if o.get("payMsg"):
            _tg("deleteMessage", chat_id=o["tg_id"], message_id=o["payMsg"])
            o["payMsg"] = None
    _refresh_client(o)
    if new == ST_NEW and cur == ST_PAY:     # чек получен: теперь заказ уходит админу (фото, цены, «Принят / Отказать»)
        _notify_new(o)
    else:
        _refresh_admins(o)
    save_order(o)
    if new == ST_DONE:
        _alert_staff(o, "🎉 Клиент получил заказ №%s (%s)." % (o["id"], _X["esc"](o["name"])))
    if new == ST_NOGOT:
        _alert_staff(o, "⚠️ <b>Клиент не получил заказ №%s</b>\n👤 %s\n📞 %s\n📍 %s\nСвяжитесь с клиентом." % (
            o["id"], _X["esc"](o["name"]), _X["esc"](o["phone"]), _X["esc"](o.get("address") or "—")))
    if new == ST_CANCEL and by == "client" and cur != ST_PAY:
        _alert_staff(o, "❌ Клиент отменил заказ №%s." % o["id"])
    return True, o


def _alert_staff(o, text):
    for chat in _recipients(o):
        _X["say"](chat, text)


def _pay_start(o, ans):
    if o["status"] != ST_PAY:
        return ans("Заказ уже оплачен или отменён", True)
    ans("")
    if o.get("payMsg"):
        _tg("deleteMessage", chat_id=o["tg_id"], message_id=o["payMsg"])
    r = _say(o["tg_id"], _pay_text(o), _kb([[("❌ Отменить заказ", "so:ccl:%s" % o["id"])]]))
    o["payMsg"] = (r or {}).get("message_id") if r else None
    o["payShown"] = True
    save_order(o)


def _receipt(chat, m):
    """Клиент прислал чек (фото/файл) после нажатия «Оплатить». True — сообщение обработано."""
    o = None
    for r in _q("SELECT id FROM orders WHERE tg_id=? AND status=? ORDER BY created DESC", (chat, ST_PAY)):
        x = get_order(r["id"])
        if x and x.get("payShown"):
            o = x
            break
    if not o:
        return False
    if o.get("payMsg"):                                 # сообщение с реквизитами удаляем
        _tg("deleteMessage", chat_id=chat, message_id=o["payMsg"])
        o["payMsg"] = None
    o["paidAt"], o["receiptMsg"] = int(time.time()), m.get("message_id")
    save_order(o)
    ok, res = set_status(o["id"], ST_NEW, "client")
    if not ok:
        return True
    for a in _recipients(res):
        try:
            _X["say"](a, "🧾 Чек об оплате заказа №%s" % res["id"])
            _tg("copyMessage", chat_id=a, from_chat_id=chat, message_id=m.get("message_id"))
        except Exception:
            log.exception("receipt copy")
    return True


# ═════════════════════════ рассрочка Alif в боте магазина (кредит только через Alif) ═════════════════════════
CR_PROVIDER = "Alif Корти Салом"
CONV_IDLE = 1200       # сек: клиент не ответил 20 минут — разговор окончен
ADMIN_REL = {}         # чат админа -> чат клиента: его текст уходит клиенту, пока разговор открыт
CONV = {}              # чат клиента -> {"oid", "open", "why", "last", "waitFor"}


def _cr_rates():
    """Наценки 3/6/12 мес. — из настроек сайта (settings/main.hzCreditRates), иначе 10/15/20 %."""
    r = {"3": 10.0, "6": 15.0, "12": 20.0}
    try:
        db = _X.get("db")
        s = ((db.collection("settings").document("main").get().to_dict() or {}).get("hzCreditRates")) if db else None
        if isinstance(s, dict):
            for k in ("3", "6", "12"):
                if s.get(k) is not None:
                    r[k] = float(s[k])
    except Exception:
        log.exception("credit rates")
    return r


def _cr_quote(base, term):
    """План рассрочки для суммы base (товары без доставки под заказ). None — срок недоступен (только 3, 6, 12 мес.)."""
    import math
    base = float(base)
    if term in ("3", "6", "12"):
        parts, rate = int(term), _cr_rates()[term]
    else:
        return None
    markup = float(math.floor(base * rate / 100 + 0.5))     # как Math.round на сайте
    total = base + markup
    return {"provider": CR_PROVIDER, "term": term, "parts": parts, "rate": rate, "markup": markup,
            "total": total, "perPart": round(total / parts, 2)}


def _cr_dates(inst, start):
    """Даты платежей: через неделю (1 неделя) или раз в месяц."""
    import calendar
    if inst["term"] == "w":
        return [start + timedelta(days=7)]
    out = []
    for i in range(1, inst["parts"] + 1):
        y, m = divmod(start.month - 1 + i, 12)
        y, m = start.year + y, m + 1
        out.append(start.replace(year=y, month=m, day=min(start.day, calendar.monthrange(y, m)[1])))
    return out


def _cr_schedule(inst):
    ds = _cr_dates(inst, datetime.now(TZ))
    name = (lambda i: "%d-й платёж" % (i + 1)) if inst["parts"] > 1 else (lambda i: "Платёж")
    return "\n".join("%s: <b>%s</b> — %s" % (name(i), d.strftime("%d.%m.%Y"), _money(inst["perPart"])) for i, d in enumerate(ds))


def _cr_summary(o):
    """Сводка по заказу и плану платежей. Только наши данные, без пользовательского текста."""
    inst = o.get("installment") or {}
    if inst.get("parts", 1) > 1:
        plan = "%d мес., по <b>%s</b> в месяц · всего %s" % (inst["parts"], _money(inst["perPart"]), _money(inst["total"]))
    else:
        plan = "1 неделя, одним платежом <b>%s</b>" % _money(inst.get("total", o["total"]))
    return "Заказ №%s на %s\nРассрочка: %s" % (o["id"], _money(o["total"]), plan)


def _cr_btn(text, data, style=None):
    b = {"text": text, "callback_data": data}
    if style:
        b["style"] = style
    return b


def _cr_intro(chat, o):
    """Старт вопросов по кредиту: если аккаунта нет — сначала регистрация, потом карта Alif."""
    if not user_by_tg(chat):
        o["creditSess"] = {"step": "reg", "data": {}}
        save_order(o)
        rows = []
        site = _site_url()
        if site.lower().startswith("https://"):
            rows.append([{"text": "📝 Зарегистрироваться", "url": site + "/?reg=1"}])
        rows.append([_cr_btn("✅ Я зарегистрировался", "crs:go:" + o["id"], "success")])
        return _say(chat, "🏦 <b>Оформление кредита Alif</b>\n\n" + _cr_summary(o) +
                    "\n\nЧтобы оформить кредит, сначала зарегистрируйтесь в KORVON.SHOP и подключите Telegram к аккаунту. "
                    "После регистрации нажмите «Я зарегистрировался».", {"inline_keyboard": rows})
    o["creditSess"] = {"step": "alif", "data": {}}
    save_order(o)
    _say(chat, "🏦 <b>Оформление кредита Alif</b>\n\n" + _cr_summary(o) + "\n\nОтвечайте кнопками и текстом.")
    _cr_ask_alif(chat, o["id"])


def _cr_ask_alif(chat, oid):
    _say(chat, "💳 У вас есть карта <b>Alif</b>?", {"inline_keyboard": [[
        _cr_btn("✅ Да", "crs:a1:%s" % oid, "success"), _cr_btn("❌ Нет", "crs:a0:%s" % oid, "danger")]]})


def _cr_ask_korti(chat, oid):
    _say(chat, "📘 Есть ли у вас <b>Корти Салом</b> и брали ли вы кредит раньше?", {"inline_keyboard": [
        [_cr_btn("Корти Салом есть, кредит первый раз", "crs:k1:%s" % oid, "primary")],
        [_cr_btn("Есть, брал кредит много раз", "crs:k2:%s" % oid, "success")],
        [_cr_btn("Корти Салом нет", "crs:k0:%s" % oid, "danger")]]})


def _cr_ask_phone(chat):
    _say(chat, "📱 Укажите ваш мобильный телефон.\nНажмите «Отправить мой номер» или напишите номер.",
         {"keyboard": [[{"text": "📱 Отправить мой номер", "request_contact": True}]], "resize_keyboard": True, "one_time_keyboard": True})


def _cr_ask_alif_no(chat):
    _say(chat, "🔢 Укажите номер вашего <b>Alif</b> банка.", {"remove_keyboard": True})


def _cr_decline(chat, o, code):
    o.pop("creditSess", None)
    o["creditStatus"] = "declined"
    save_order(o)
    if code == "no_alif":
        txt = "Извините, мы оформим рассрочку через банк Alif. Если у вас нет Alif банка, мы не можем оформить на вас кредит."
    else:
        txt = "Извините, мы не можем оформить на вас кредит, так как у вас нет Корти Салом."
    _say(chat, txt + "\n\nЗаказ №%s сохранён. Свяжитесь с магазином, чтобы выбрать другой способ оплаты." % o["id"])


def _cr_finish(chat, o):
    """Все данные собраны: заявка уходит админам с кнопками."""
    sess = o.pop("creditSess", None) or {}
    data = sess.get("data") or {}
    o["creditStatus"] = "review"
    o["creditApp"] = {"phone": data.get("phone"), "alifNumber": data.get("alifNumber"), "kortiSalom": data.get("history"), "ts": int(time.time())}
    save_order(o)
    _say(chat, "⏳ Ваши данные проверяются, пожалуйста подождите. Мы сообщим результат здесь.")
    user = user_by_tg(chat) or {}
    hist = {"first": "есть, кредит первый раз", "many": "есть, брал кредит много раз"}.get(data.get("history"), "—")
    text = ("🏦 <b>Заявка на кредит Alif</b>\n%s\nКлиент: %s\nТелефон: %s\nНомер Alif: %s\nКорти Салом: %s" % (
        _cr_summary(o), _X["esc"](user.get("fio") or o.get("name") or "—"), _X["esc"](data.get("phone") or "—"),
        _X["esc"](data.get("alifNumber") or "—"), _X["esc"](hist)))
    mk = {"inline_keyboard": [
        [_cr_btn("✅ Одобрить", "crx:ok:%s" % o["id"], "success"), _cr_btn("❌ Отказ", "crx:no:%s" % o["id"], "danger")],
        [_cr_btn("✉️ Написать клиенту", "crx:msg:%s" % o["id"])]]}
    for a in sorted(set(_X["admin_ids"]())):
        try:
            _tg("sendMessage", chat_id=a, text=text, parse_mode="HTML", reply_markup=mk)
        except Exception:
            log.exception("credit admin card")


def _cr_order_for(chat):
    """Заказ этого чата, по которому сейчас идут вопросы о кредите."""
    for r in _q("SELECT id FROM orders WHERE tg_id=? ORDER BY created DESC LIMIT 30", (int(chat),)):
        o = get_order(r["id"])
        if o and o.get("creditSess"):
            return o
    return None


def _cr_message(chat, m, o):
    """Текст и контакт клиента на шагах телефона и номера Alif. Всегда True — сообщение обработано."""
    sess = o.get("creditSess") or {}
    step = sess.get("step")
    text = (m.get("text") or "").strip()
    contact = (m.get("contact") or {}).get("phone_number") or ""
    if step == "phone":
        digits = re.sub(r"\D", "", contact or text)
        if not 9 <= len(digits) <= 15:
            _say(chat, "Введите номер телефона, например +992 900 00 00 00, или нажмите «Отправить мой номер».")
            return True
        sess["data"]["phone"] = "+" + digits
        sess["step"] = "alif_no"
        save_order(o)
        _cr_ask_alif_no(chat)
        return True
    if step == "alif_no":
        digits = re.sub(r"\D", "", text)
        if not 9 <= len(digits) <= 15:
            _say(chat, "Введите номер вашего Alif банка, например +992 900 00 00 00.")
            return True
        sess["data"]["alifNumber"] = "+" + digits
        _cr_finish(chat, o)
        return True
    _say(chat, "Пожалуйста, ответьте кнопкой под вопросом.")
    return True


def _chat_log(tg_id, who, text, oid=None):
    """Сохранить сообщение разговора, чтобы клиент видел переписку в мини-аппе."""
    try:
        _q("INSERT INTO chatlog(tg_id, who, oid, text, created) VALUES(?,?,?,?,?)",
           (int(tg_id), who, str(oid or ""), str(text or "")[:4000], int(time.time())), commit=True)
    except Exception:
        log.exception("chat log")


def _chat_history(tg_id, limit=200):
    rows = _q("SELECT id, who, oid, text, created FROM chatlog WHERE tg_id=? ORDER BY id DESC LIMIT ?", (int(tg_id), int(limit)))
    return [dict(r) for r in reversed(rows)]


def _conv_open(client, oid, wait_for):
    """Открыть разговор с клиентом по заказу. wait_for: «client» — ждём ответа клиента, таймер 20 минут."""
    with _L:
        st = CONV.get(client) or {}
        st.update(oid=oid, open=True, why="", last=time.time(), waitFor=wait_for)
        CONV[client] = st


def _conv_end(client, why, drop_admins=False):
    with _L:
        st = CONV.get(client)
        if st:
            st.update(open=False, why=why)
        if drop_admins:
            for a in [a for a, c in ADMIN_REL.items() if c == client]:
                ADMIN_REL.pop(a, None)


def _conv_to_admins(text, oid, buttons=True):
    rows = [[_cr_btn("✏️ Ответить", "crx:msg:%s" % oid)], [_cr_btn("⛔ Завершить чат", "crx:end:%s" % oid, "danger")]] if buttons else None
    for a in sorted(set(_X["admin_ids"]())):
        try:
            _tg("sendMessage", chat_id=a, text=text, parse_mode="HTML", **({"reply_markup": {"inline_keyboard": rows}} if rows else {}))
        except Exception:
            log.exception("conv admin notify")


def _conv_admin(chat, m):
    """Текст админа клиенту. False — разговор уже не открыт (тогда сообщение обрабатывается как обычно)."""
    client = ADMIN_REL.get(chat)
    st = CONV.get(client) or {}
    if not st.get("open"):
        ADMIN_REL.pop(chat, None)
        _say(chat, "⏱ Разговор с клиентом закрыт. Нажмите «Ответить» у сообщения клиента, чтобы продолжить.")
        return True
    text = (m.get("text") or "").strip()
    if not text:
        _say(chat, "Отправьте текст сообщения клиенту.")
        return True
    _conv_open(client, st.get("oid"), "client")
    _say(client, "💬 <b>Сообщение от KORVON.SHOP</b> (заказ №%s):\n%s" % (st.get("oid"), _X["esc"](text)))
    _chat_log(client, "admin", text, st.get("oid"))
    _say(chat, "✅ Отправлено клиенту.", {"inline_keyboard": [[_cr_btn("⛔ Завершить чат", "crx:end:%s" % st.get("oid"), "danger")]]})
    return True


def _conv_client(chat, m):
    """Ответ клиента — админу. True — сообщение обработано (в том числе когда разговор окончен)."""
    st = CONV.get(chat)
    text = (m.get("text") or "").strip()
    if not st or not text:
        return False
    if not st.get("open"):
        if st.get("why") == "timeout":
            _say(chat, "⏱ <b>Разговор окончен</b>: вы не ответили в течение 20 минут.\nЧтобы возобновить разговор, нажмите кнопку.",
                 {"inline_keyboard": [[_cr_btn("🔄 Возобновить разговор", "crr:%s" % st.get("oid"), "primary")]]})
        else:
            _say(chat, "🔚 Разговор с KORVON.SHOP завершён. Если нужна помощь, напишите в магазин.")
        return True
    _conv_open(chat, st.get("oid"), "admin")
    _chat_log(chat, "client", text, st.get("oid"))
    _conv_to_admins("💬 <b>Ответ клиента</b> (заказ №%s):\n%s" % (st.get("oid"), _X["esc"](text)), st.get("oid"))
    return True


def _conv_tick():
    """Раз в минуту: клиент не ответил 20 минут — разговор окончен, клиент получает кнопку «Возобновить»."""
    now = time.time()
    with _L:
        due = [(c, st.get("oid")) for c, st in CONV.items() if st.get("open") and st.get("waitFor") == "client" and now - st.get("last", now) > CONV_IDLE]
    for c, oid in due:
        _conv_end(c, "timeout")
        _say(c, "⏱ <b>Разговор окончен</b>: вы не ответили в течение 20 минут.\nЧтобы возобновить разговор, нажмите кнопку.",
             {"inline_keyboard": [[_cr_btn("🔄 Возобновить разговор", "crr:%s" % oid, "primary")]]})
        _conv_to_admins("⏱ Клиент не ответил 20 минут — разговор по заказу №%s окончен." % oid, oid, buttons=False)


def _conv_loop():
    while True:
        time.sleep(60)
        try:
            _conv_tick()
        except Exception:
            log.exception("conv loop")


def credit_callback(cb, act, arg):
    """Кнопки кредита: crs:<действие>:<заказ> — клиент; crx:<ok|no|msg>:<заказ> — администратор."""
    uid = cb["from"]["id"]
    ans = lambda t="", alert=False: _tg("answerCallbackQuery", callback_query_id=cb["id"], text=t, show_alert=alert)
    if act == "crr":                      # crr:<заказ> — без действия внутри
        key, oid = "", (arg or "")
    else:
        key, _, oid = (arg or "").partition(":")
    o = get_order(oid)
    if not o:
        return ans("Заказ не найден", True)
    if act == "crr":
        if uid != o.get("tg_id"):
            return ans("Это не ваш заказ", True)
        ans("Разговор возобновлён")
        _conv_open(uid, oid, "")
        _say(uid, "✅ Разговор возобновлён. Напишите сообщение — оно уйдёт в магазин.")
        _conv_to_admins("🔄 Клиент возобновил разговор по заказу №%s." % oid, oid)
        return None
    if act == "crs":
        if uid != o.get("tg_id"):
            return ans("Это не ваш заказ", True)
        ans()
        sess = o.get("creditSess")
        if not sess:
            return _say(uid, "Этот вопрос уже неактуален.")
        step = sess.get("step")
        if step == "reg" and key == "go":
            if not user_by_tg(uid):
                return _say(uid, "Аккаунт пока не найден. Сначала зарегистрируйтесь и привяжите Telegram, затем нажмите «Я зарегистрировался».")
            sess["step"] = "alif"
            save_order(o)
            return _cr_ask_alif(uid, oid)
        if step == "alif" and key in ("a0", "a1"):
            if key == "a0":
                return _cr_decline(uid, o, "no_alif")
            sess["step"] = "korti"
            save_order(o)
            return _cr_ask_korti(uid, oid)
        if step == "korti" and key in ("k0", "k1", "k2"):
            if key == "k0":
                return _cr_decline(uid, o, "no_korti")
            sess["data"]["history"] = "first" if key == "k1" else "many"
            sess["step"] = "phone"
            save_order(o)
            return _cr_ask_phone(uid)
        return _say(uid, "Этот вопрос уже неактуален.")
    if act == "crx":
        if uid not in set(_X["admin_ids"]()):
            return ans("Только для администратора", True)
        if key == "msg":
            if not o.get("tg_id"):
                return ans("Клиент ещё не привязал Telegram к заказу", True)
            _conv_open(o["tg_id"], oid, "")
            ADMIN_REL[uid] = o["tg_id"]
            ans("Напишите сообщение")
            return _say(uid, "✉️ Пишите сообщение клиенту по заказу №%s — оно уйдёт ему через бота. Когда закончите, нажмите «Завершить чат»." % oid,
                        {"inline_keyboard": [[_cr_btn("⛔ Завершить чат", "crx:end:%s" % oid, "danger")]]})
        if key == "end":
            if not o.get("tg_id"):
                return ans("Клиент не привязан", True)
            _conv_end(o["tg_id"], "admin", drop_admins=True)
            _say(o["tg_id"], "🔚 Разговор с KORVON.SHOP завершён. Если нужна помощь, напишите в магазин.")
            ans("Чат завершён")
            return _say(uid, "⛔ Чат по заказу №%s завершён. Клиент больше не сможет написать сюда." % oid)
        if not o.get("installment"):
            return ans("Для этого заказа нет рассрочки", True)
        if o.get("creditStatus") != "review":
            return ans("Уже обработано", True)
        if key == "ok":
            o["creditStatus"] = "approved"
            save_order(o)
            _say(o["tg_id"], "✅ <b>Кредит Alif одобрен!</b>\n%s\n\n📅 <b>График платежей:</b>\n%s\n\nМы напомним о каждом платеже заранее."
                 % (_cr_summary(o), _cr_schedule(o["installment"])))
        elif key == "no":
            o["creditStatus"] = "rejected"
            save_order(o)
            _say(o["tg_id"], "❌ К сожалению, заявка на рассрочку Alif отклонена. Свяжитесь с магазином, чтобы выбрать другой способ оплаты.")
        else:
            return ans("")
        ans("Готово")
        try:
            _tg("editMessageReplyMarkup", chat_id=cb["message"]["chat"]["id"], message_id=cb["message"]["message_id"],
                reply_markup={"inline_keyboard": []})
        except Exception:
            log.exception("credit admin edit")
        return None
    return ans("")


# ═════════════════════════ заказы клиентов в боте: гарантийный талон ═════════════════════════
WL_BUSY = set()    # id заказов, по которым талон сейчас собирается/отправляется


def _warranty_contacts():
    """Строки контактов для талона — из настроек сайта (settings/main: about, social)."""
    lines = []
    try:
        db = _X.get("db")
        d = (db.collection("settings").document("main").get().to_dict() or {}) if db else {}
    except Exception:
        d = {}
    about = d.get("about") or {}
    for k in ("phone1", "phone2"):
        if about.get(k):
            lines.append("☏ " + str(about[k]))
    # контакты для талона фиксированные (как попросил владелец), не из настроек сайта
    lines += ["◆ WhatsApp: +992 944442044", "◆ Telegram: +992 944442044",
              "◆ Instagram: @korvontj.shop", "✉ Gmail: idievehson808@gmail.com"]
    return lines


def _wl_markup(rows):
    return _kb(rows)


def _wl_list_view():
    rows = []
    for r in _q("SELECT id FROM orders ORDER BY created DESC LIMIT 20"):
        o = get_order(r["id"])
        if not o:
            continue
        mark = "✅ " if o.get("warrantySent") else ""
        rows.append([("%s№%s · %s" % (mark, o["id"], o.get("name") or "Клиент"), "so:wo:%s" % o["id"])])
    rows.append([("🔄 Обновить", "so:wl")])
    text = "<b>Заказы клиентов</b>\nНажмите на заказ, чтобы открыть его и отправить гарантийный талон.\n✅ — талон уже отправлен."
    return text, _wl_markup(rows)


def _wl_order_view(o):
    esc = _X["esc"]
    when = datetime.fromtimestamp(o["created"], TZ).strftime("%d.%m.%Y %H:%M")
    sent = ""
    if o.get("warrantySent"):
        sent = "\n\n✅ Талон отправлен: %s · гарантия %s" % (datetime.fromtimestamp(o["warrantySent"], TZ).strftime("%d.%m.%Y %H:%M"), o.get("warrantyPeriod") or "1 год")
        if (o.get("warrantyBot") or {}).get("ok") is False:
            sent += "\n⚠️ В Telegram не ушёл: %s" % esc((o.get("warrantyBot") or {}).get("error") or "")
    text = ("<b>Заказ №%s</b> · %s\nКлиент: %s\nТелефон: %s\n\n<b>Покупки:</b>\n%s\n\n<b>Итого: %s</b>%s"
            % (o["id"], when, esc(o.get("name") or "—"), esc(o.get("phone") or "—"), _items_text(o), _money(o["total"]), sent))
    rows = [[("📄 Отправить талон", "so:wt:%s" % o["id"])], [("⬅ К списку", "so:wl")]]
    return text, _wl_markup(rows)


def _wl_pdf_order(o):
    """Данные заказа для PDF: количество и цены в том виде, как в карточке заказа."""
    items = []
    for it in o.get("items") or []:
        if it.get("preorder"):
            qty = int(it.get("qty") or 0) * int(it.get("packQty") or 0)
            price = float(it.get("unitPrice") or 0)
        else:
            qty = int(it.get("qty") or 1)
            price = float(it.get("price") or 0)
        name = it.get("name") or "Товар"
        var = ", ".join(x for x in (("размер " + it["size"]) if it.get("size") else "", ("цвет " + it["color"]) if it.get("color") else "") if x)
        items.append({"name": name + (" (%s)" % var if var else ""), "qty": qty, "price": price})
    created = datetime.fromtimestamp(o["created"], TZ)
    return {"id": o["id"], "clientName": o.get("name") or "", "clientPhone": o.get("phone") or "",
            "items": items, "total": o.get("total"), "createdAt": created}


def _wl_period_view(o):
    oid = o["id"]
    text = ("<b>Срок гарантии для заказа №%s</b>\n%s\n\nВыберите срок — после этого талон уйдёт клиенту в бот и в приложение."
            % (oid, _X["esc"](o.get("name") or "")))
    rows = [[("1 месяц", "so:wd:%s:1" % oid), ("3 месяца", "so:wd:%s:3" % oid)],
            [("6 месяцев", "so:wd:%s:6" % oid), ("1 год", "so:wd:%s:12" % oid)],
            [("⬅ К заказу", "so:wo:%s" % oid)]]
    return text, _kb(rows)


def _wl_send_warranty(chat, mid, o, months=12):
    """Талон: сборка PDF → отправка клиенту в Telegram → сохранение в заказе (виден в приложении). Проценты — по этапам."""
    oid = o["id"]
    import warranty_pdf
    _, short = warranty_pdf.period_label(months)

    def show(pct, text, markup=None):
        t = "%s · %d%%" % (text, pct)
        if mid:
            _tg("editMessageText", chat_id=chat, message_id=mid, text=t, parse_mode="HTML", reply_markup=markup or {"inline_keyboard": []})
        else:
            _say(chat, t, markup)

    back = _kb([[("⬅ К заказам", "so:wl")], [("⬅ К заказу", "so:wo:%s" % oid)]])
    try:
        show(10, "⏳ Сборка талона…")
        pdf = warranty_pdf.build(_wl_pdf_order(o), _warranty_contacts(), months=months)
        show(60, "⏳ Талон собран, отправка клиенту…")
        now = int(time.time())
        o["warrantyPdf"] = base64.b64encode(pdf).decode()     # клиент откроет талон в своей истории заказов в приложении
        o["warrantyAt"] = now
        o["warrantyMonths"] = int(months)
        o["warrantyPeriod"] = short
        bot_ok, bot_err = False, ""
        if o.get("tg_id"):
            try:
                r = requests.post("https://api.telegram.org/bot%s/sendDocument" % _X["token"],
                                  data={"chat_id": o["tg_id"], "caption": "📄 Ваш гарантийный талон по заказу №%s — гарантия %s." % (oid, short)},
                                  files={"document": ("Гарантийный талон KORVON.SHOP.pdf", pdf, "application/pdf")}, timeout=90)
                try:
                    j = r.json()
                except Exception:
                    j = {}
                bot_ok = r.status_code == 200 and bool(j.get("ok"))
                bot_err = "" if bot_ok else str(j.get("description") or ("Telegram: код %s" % r.status_code))
            except Exception as e:
                log.exception("warranty bot send")
                bot_err = "нет связи с Telegram: %s" % str(e)[:160]
        else:
            bot_err = "клиент не привязал Telegram — талон доступен только в приложении"
        o["warrantyBot"] = {"ok": bot_ok, "error": bot_err}
        o["warrantySent"] = now
        save_order(o)
        if bot_ok:
            show(100, "✅ Талон (гарантия %s) отправлен клиенту в бот и в приложение" % short, back)
        else:
            show(100, "✅ Талон (гарантия %s) сохранён в приложении клиента. В бот не отправлен: %s" % (short, _X["esc"](bot_err)), back)
    except Exception as e:
        log.exception("warranty build/send")
        show(0, "⚠️ Талон не отправлен: %s" % _X["esc"](str(e)[:200]), back)
    finally:
        WL_BUSY.discard(oid)


def _wl_cb(cb, act, oid, ans):
    uid = cb["from"]["id"]
    if uid not in set(_X["admin_ids"]()):
        return ans("Только для администратора", True)
    msg = cb.get("message") or {}
    chat = (msg.get("chat") or {}).get("id") or uid
    mid = msg.get("message_id")
    ans("")
    if act == "wl":
        text, mk = _wl_list_view()
        return _tg("editMessageText", chat_id=chat, message_id=mid, text=text, parse_mode="HTML", reply_markup=mk) if mid else _say(chat, text, mk)
    months = 12
    if act == "wd":                      # oid = "<номер>:<месяцы>"
        oid, _, m = oid.partition(":")
        months = int(m or 12)
    o = get_order(oid)
    if not o:
        return ans("Заказ не найден", True)
    if act == "wo":
        text, mk = _wl_order_view(o)
        return _tg("editMessageText", chat_id=chat, message_id=mid, text=text, parse_mode="HTML", reply_markup=mk) if mid else _say(chat, text, mk)
    if act == "wt":                      # сначала выбираем срок гарантии
        text, mk = _wl_period_view(o)
        return _tg("editMessageText", chat_id=chat, message_id=mid, text=text, parse_mode="HTML", reply_markup=mk) if mid else _say(chat, text, mk)
    if act == "wd":
        if oid in WL_BUSY:
            return ans("Талон уже отправляется", True)
        WL_BUSY.add(oid)
        return _wl_send_warranty(chat, mid, o, months=months)



def callback(cb, arg):
    """Кнопки so:<действие>:<id> из бота."""
    uid = cb["from"]["id"]
    act, _, oid = arg.partition(":")
    ans = lambda t, alert=False: _tg("answerCallbackQuery", callback_query_id=cb["id"], text=t, show_alert=alert)
    if act in ("fbl", "fba", "fbd"):
        return _fb_cb(cb, act, ans)
    if act in ("chl", "cha", "chd", "chx", "pba", "pby", "pbs"):
        return _channels_cb(cb, act, oid, ans)
    if act in ("qs", "qc", "qn", "qy", "qx", "qh"):
        return _qo_cb(cb, act, oid, ans)
    if act in ("wl", "wo", "wt", "wd"):
        return _wl_cb(cb, act, oid, ans)
    o = get_order(oid)
    if not o:
        return ans("Заказ не найден", True)
    staff = {"acc": ST_ACC, "snt": ST_SENT, "adc": ST_CANCEL}
    if act in staff:
        if not _can_manage(uid, o):
            return ans("Только для администратора", True)
        ok, res = set_status(oid, staff[act], "staff:%s" % uid, "Отменён магазином" if act == "adc" else None)
        return ans("Готово" if ok else res, not ok)
    if uid != o["tg_id"]:
        return ans("Это не ваш заказ", True)
    if act == "pay":
        return _pay_start(o, ans)
    cl = {"got": ST_DONE, "nog": ST_NOGOT, "ccl": ST_CANCEL}.get(act)
    if not cl:
        return ans("")
    ok, res = set_status(oid, cl, "client", "Отменён клиентом")
    return ans("Спасибо!" if ok else res, not ok)



# ═════════════════════════ каналы: анонс нового товара ═════════════════════════
CH_WAIT = {}       # chat админа -> ждём канал (@username, id или пересланное сообщение из канала)
QO = {}            # chat -> сессия быстрого заказа в боте


def get_channels():
    r = _q("SELECT v FROM meta WHERE k='channels'", one=True)
    try:
        return json.loads(r["v"]) if r else []
    except Exception:
        return []


FB_WAIT = {}       # chat админа -> ждём firebaseConfig для сайта
FB_KEYS = ("apiKey", "authDomain", "databaseURL", "projectId", "storageBucket", "messagingSenderId", "appId", "measurementId", "vapidKey")


def get_site_fb():
    r = _q("SELECT v FROM meta WHERE k='site_fb'", one=True)
    try:
        return json.loads(r["v"]) if r else None
    except Exception:
        return None


def _set_site_fb(cfg):
    if cfg:
        _q("INSERT OR REPLACE INTO meta(k,v) VALUES('site_fb',?)", (json.dumps(cfg, ensure_ascii=False),), commit=True)
    else:
        _q("DELETE FROM meta WHERE k='site_fb'", commit=True)
    _DIRTY.add("meta")


def _parse_fb(text):
    """Достаёт поля firebaseConfig из JS-блока или JSON. Понимает любые кавычки (в том числе «умные» из Telegram/iOS)."""
    s = str(text or "")
    for ch in "\u201c\u201d\u201e\u201f\u00ab\u00bb\u2033\uff02":
        s = s.replace(ch, '"')
    for ch in "\u2018\u2019\u201a\u201b\u2032\uff07`":
        s = s.replace(ch, "'")
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    cfg = {}
    for k in FB_KEYS:
        m = re.search(r"""(?<![A-Za-z0-9_])["']?%s["']?\s*[:=]\s*["']?([^"'\s,}]+)""" % k, s)
        if m:
            cfg[k] = m.group(1).strip()
    if cfg.get("projectId") and not cfg.get("authDomain"):
        cfg["authDomain"] = cfg["projectId"] + ".firebaseapp.com"
    return cfg


def _fb_menu(chat):
    cfg = get_site_fb()
    rows = [[{"text": "✏️ Указать / заменить config", "callback_data": "so:fba"}]]
    if cfg:
        rows.append([{"text": "🗑 Удалить config", "callback_data": "so:fbd"}])
    rows.append([{"text": "⬅️ Меню", "callback_data": "bt:menu"}])
    txt = "🔥 <b>Firebase для сайта</b>\n\nСайт при запуске сам забирает эти данные у бота, в index.html их вписывать не нужно.\n\n"
    txt += ("Сейчас: проект <b>%s</b>" % _X["esc"](cfg.get("projectId", "?"))) if cfg else "Сейчас: не задано."
    _say(chat, txt, {"inline_keyboard": rows})


def _fb_cb(cb, act, ans):
    uid = cb["from"]["id"]
    if uid not in set(_X["admin_ids"]()):
        return ans("Только для администратора", True)
    ans("")
    if act == "fbl":
        FB_WAIT.pop(uid, None)
        return _fb_menu(uid)
    if act == "fba":
        FB_WAIT[uid] = time.time()
        return _say(uid, "Отправьте <b>одним сообщением</b> блок <code>firebaseConfig</code> из консоли Firebase "
                         "(Project settings → Your apps → Web app). Нужны минимум apiKey, projectId, appId.",
                    {"inline_keyboard": [[{"text": "Отмена", "callback_data": "so:fbl"}]]})
    if act == "fbd":
        _set_site_fb(None)
        return _fb_menu(uid)


def _set_channels(lst):
    _q("INSERT OR REPLACE INTO meta(k,v) VALUES('channels',?)", (json.dumps(lst, ensure_ascii=False),), commit=True)
    _DIRTY.add("meta")


def _site_url():
    u = (os.environ.get("SITE_URL", "") or "").strip().rstrip("/")
    return ("https://" + u if u and not u.lower().startswith("http") else u)


def _links(pid):
    """(ссылка «Посмотреть на сайте», ссылка «Заказать»). Если задан MINIAPP_LINK (https://t.me/бот/приложение) — мини-апп открывается сразу на товаре."""
    bot = _X["bot_username"]() or ""
    ma = (os.environ.get("MINIAPP_LINK", "") or "").strip().rstrip("/")
    view = ("%s?startapp=p_%s" % (ma, pid)) if ma else ("https://t.me/%s?start=p_%s" % (bot, pid))
    return view, "https://t.me/%s?start=o_%s" % (bot, pid)


def _channels_menu(chat):
    chs = get_channels()
    rows = [[{"text": "🗑 " + (c.get("title") or c["id"])[:32], "callback_data": "so:chd:%d" % i}] for i, c in enumerate(chs)]
    rows.append([{"text": "➕ Добавить канал", "callback_data": "so:cha"}])
    rows.append([{"text": "⬅️ Меню", "callback_data": "bt:menu"}])
    txt = "📢 <b>Каналы для новых товаров</b>\n\nПри публикации нового товара бот отправит в канал главное фото, название, цену и кнопки «Посмотреть на сайте» и «Заказать».\n"
    txt += ("\nПодключено:\n" + "\n".join("• %s" % _X["esc"](c.get("title") or c["id"]) for c in chs)) if chs else "\nКаналов пока нет."
    txt += "\n\nЧтобы добавить: сначала сделайте бота администратором канала (право «Публикация сообщений»)."
    _say(chat, txt, {"inline_keyboard": rows})


def _channels_cb(cb, act, arg, ans):
    uid = cb["from"]["id"]
    if uid not in set(_X["admin_ids"]()):
        return ans("Только для администратора", True)
    if act == "chl":
        ans("")
        CH_WAIT.pop(uid, None)
        return _channels_menu(uid)
    if act == "cha":
        ans("")
        CH_WAIT[uid] = time.time()
        return _say(uid, "Отправьте <b>@username канала</b> или его числовой id (-100…), либо перешлите сюда любое сообщение из канала.",
                    {"inline_keyboard": [[{"text": "Отмена", "callback_data": "so:chx"}]]})
    if act == "chx":
        CH_WAIT.pop(uid, None)
        ans("Отменено")
        return _channels_menu(uid)
    if act == "pba":
        ans("")
        chs = get_channels()
        if not chs:
            return _say(uid, "Сначала подключите канал: «📢 Каналы» → «➕ Добавить канал».")
        n = len(_pub_products())
        return _say(uid, "📢 <b>Опубликовать ВСЕ товары в канал?</b>\n\nТоваров: <b>%d</b>, каналов: <b>%d</b>.\nКаждый товар уйдёт отдельным постом (фото, название, цена, кнопки). Из-за лимита Telegram это займёт примерно %d мин. Остановить можно в любой момент." % (
            n, len(chs), max(1, int(n * 3.2 / 60))), {"inline_keyboard": [[{"text": "✅ Да, опубликовать", "callback_data": "so:pby"}], [{"text": "Отмена", "callback_data": "bt:menu"}]]})
    if act == "pby":
        ok, res = publish_all(uid)
        ans("Запущено" if ok else res, not ok)
        if ok:
            _say(uid, "⏳ Публикую %d товаров в канал. Итог пришлю сюда.%s" % (res, ""), {"inline_keyboard": [[{"text": "⏹ Остановить", "callback_data": "so:pbs"}]]})
        return
    if act == "pbs":
        PUB["stop"] = True
        return ans("Останавливаю после текущего товара")
    if act == "chd":
        chs = get_channels()
        try:
            chs.pop(int(arg))
        except Exception:
            return ans("Не найдено", True)
        _set_channels(chs)
        ans("Канал отключён")
        return _channels_menu(uid)


def on_message(chat, m):
    """Ждём канал или firebaseConfig от админа. True — сообщение обработано."""
    _t = (m.get("text") or "").strip()
    if _t.startswith("/start c_"):          # запасной путь, если бот не передал c_ в deeplink()
        claim_start(chat, m.get("from") or {}, _t[9:].strip())
        return True
    if chat in QO and QO[chat].get("waitContact") and not _t.startswith("/"):
        return _qo_contact(chat, _t)
    if chat in ADMIN_REL and chat in set(_X["admin_ids"]()) and not _t.startswith("/") and _conv_admin(chat, m):
        return True
    if not _t.startswith("/") and not (m.get("photo") or m.get("document")):
        co = _cr_order_for(chat)
        if co:
            return _cr_message(chat, m, co)
        if _conv_client(chat, m):
            return True
    if (m.get("photo") or m.get("document")) and _receipt(chat, m):
        return True
    if chat in FB_WAIT and chat in set(_X["admin_ids"]()):
        cfg = _parse_fb(m.get("text") or "")
        miss = [k for k in ("apiKey", "projectId", "appId") if not cfg.get(k)]
        if miss:
            _say(chat, "Не нашёл поля: %s (нашёл: %s). Пришлите блок firebaseConfig целиком, одним сообщением." % (", ".join(miss), ", ".join(cfg) or "ничего"))
            return True
        _set_site_fb(cfg)
        FB_WAIT.pop(chat, None)
        try:
            _tg("deleteMessage", chat_id=chat, message_id=m.get("message_id"))
        except Exception:
            pass
        _say(chat, "✅ Firebase для сайта сохранён: проект <b>%s</b>. Обновите сайт." % _X["esc"](cfg["projectId"]))
        _fb_menu(chat)
        return True
    if chat not in CH_WAIT or chat not in set(_X["admin_ids"]()):
        return False
    ref = None
    fc = m.get("forward_from_chat") or ((m.get("forward_origin") or {}).get("chat"))
    if fc:
        ref = fc.get("id")
    else:
        t = (m.get("text") or "").strip()
        mm = re.search(r"(?:t\.me/|@)([A-Za-z][\w]{3,})|^(-100\d+)$", t)
        ref = ("@" + mm.group(1)) if mm and mm.group(1) else (int(mm.group(2)) if mm and mm.group(2) else None)
    if not ref:
        _say(chat, "Не понял. Пришлите @username канала, id вида -100… или перешлите сообщение из канала.")
        return True
    info = _tg("getChat", chat_id=ref)
    if not info or info.get("type") != "channel":
        _say(chat, "Канал не найден (или это не канал). Проверьте адрес и что бот добавлен в канал.")
        return True
    me = _tg("getMe") or {}
    mem = _tg("getChatMember", chat_id=info["id"], user_id=me.get("id")) or {}
    if mem.get("status") != "administrator" or not mem.get("can_post_messages", True):
        _say(chat, "Бот не администратор этого канала или нет права «Публикация сообщений». Добавьте бота в администраторы и отправьте канал снова.")
        return True
    chs = [c for c in get_channels() if c["id"] != info["id"]]
    chs.append({"id": info["id"], "title": info.get("title") or "", "username": info.get("username") or ""})
    _set_channels(chs)
    CH_WAIT.pop(chat, None)
    _say(chat, "✅ Канал «%s» подключён. Новые товары будут публиковаться в нём автоматически." % _X["esc"](info.get("title") or ""))
    _channels_menu(chat)
    return True


def post_to_channels(p):
    """Пост о новом товаре: главное фото, название, цена (старая зачёркнута) и две кнопки. Ничего лишнего."""
    chs = get_channels()
    if not chs:
        return 0
    esc = _X["esc"]
    pid = p["id"]
    done = 0
    view, order = _links(pid)
    cap = "<b>%s</b>\n\n💰 %s" % (esc(p.get("name") or ""), _money(p.get("price") or 0))
    try:
        if p.get("oldPrice") and float(p["oldPrice"]) > float(p.get("price") or 0):
            cap = "<b>%s</b>\n\n💰 <b>%s</b>  <s>%s</s>" % (esc(p.get("name") or ""), _money(p["price"]), _money(p["oldPrice"]))
    except Exception:
        pass
    markup = {"inline_keyboard": [[{"text": "👁 Посмотреть на сайте", "url": view}, {"text": "🛒 Заказать", "url": order}]]}
    img = (p.get("images") or [None])[0]
    photo = _photo_bytes({"img": img}) if isinstance(img, str) else None
    for c in chs:
        try:
            if photo:
                r = requests.post("https://api.telegram.org/bot%s/sendPhoto" % _X["token"],
                                  data={"chat_id": c["id"], "caption": cap, "parse_mode": "HTML", "reply_markup": json.dumps(markup)},
                                  files={"photo": ("p.jpg", photo)}, timeout=90)
                ok = r.status_code == 200 and r.json().get("ok")
                err = "" if ok else r.text[:200]
            else:
                ok = _tg("sendMessage", chat_id=c["id"], text=cap, parse_mode="HTML", reply_markup=markup) is not None
                err = "" if ok else "sendMessage"
            if ok:
                done += 1
            if not ok:
                _X["notify"]("Не удалось опубликовать товар «%s» в канале %s: <code>%s</code>" % (esc(p.get("name") or ""), esc(c.get("title") or c["id"]), esc(err)), key="chpost" + str(c["id"]), every=600)
        except Exception:
            log.exception("channel post")
    return done


def notify_subscribers(p):
    """Личное сообщение подписчикам: фото, название, цена и кнопка «Посмотреть» (открывает мини-приложение)."""
    rows = _q("SELECT tg_id FROM users WHERE notify=1")
    if not rows:
        return 0
    esc = _X["esc"]
    view, _o = _links(p["id"])
    cap = "🆕 <b>Новинка!</b>\n\n<b>%s</b>\n\n💰 %s" % (esc(p.get("name") or ""), _money(p.get("price") or 0))
    markup = {"inline_keyboard": [[{"text": "👁 Посмотреть", "url": view}]]}
    img = (p.get("images") or [None])[0]
    photo = _photo_bytes({"img": img}) if isinstance(img, str) else None
    n = 0
    for r in rows:
        try:
            if photo:
                rr = requests.post("https://api.telegram.org/bot%s/sendPhoto" % _X["token"],
                                   data={"chat_id": r["tg_id"], "caption": cap, "parse_mode": "HTML", "reply_markup": json.dumps(markup)},
                                   files={"photo": ("p.jpg", photo)}, timeout=60)
                ok = rr.status_code == 200
            else:
                ok = _tg("sendMessage", chat_id=r["tg_id"], text=cap, parse_mode="HTML", reply_markup=markup) is not None
            n += 1 if ok else 0
        except Exception:
            log.exception("notify_subscribers")
        time.sleep(0.06)    # не упираться в лимит Telegram (~30 сообщений/сек)
    return n


def announce(pid):
    """Вызывается ботом при создании НОВОГО товара (не при импорте)."""
    def run():
        try:
            import catalog_sync
            p = catalog_sync.get_product(pid)
            if p:
                post_to_channels(p)
                notify_subscribers(p)
        except Exception:
            log.exception("announce")
    threading.Thread(target=run, daemon=True).start()



# ═════════════════════════ массовая публикация всех товаров в каналы ═════════════════════════
PUB = {"run": False, "stop": False, "done": 0, "total": 0, "fail": 0}


def _pub_products(ids=None):
    import catalog_sync
    lst = [p for p in catalog_sync.products() if p.get("active") is not False and not p.get("hidden")]
    if ids:
        want = set(ids)
        lst = [p for p in lst if p.get("id") in want]
    # старые первыми, новые — последними (внизу ленты канала)
    lst.sort(key=lambda p: ((p.get("createdAt") or {}).get("seconds") or 0) if isinstance(p.get("createdAt"), dict) else 0)
    return lst


def publish_all(chat, ids=None):
    """Запускает публикацию в фоне. Возвращает (ok, сообщение|число товаров)."""
    chs = get_channels()
    if not chs:
        return False, "В боте не подключены каналы: /menu → 📢 Каналы → «Добавить канал»."
    with _L:
        if PUB["run"]:
            return False, "Публикация уже идёт: %d из %d" % (PUB["done"], PUB["total"])
        lst = _pub_products(ids)
        if not lst:
            return False, "Нет товаров для публикации."
        PUB.update(run=True, stop=False, done=0, total=len(lst), fail=0)

    def job():
        t0 = time.time(); fails_in_row = 0
        try:
            for i, p in enumerate(lst):
                if PUB["stop"]:
                    break
                n = post_to_channels(p)
                PUB["done"] = i + 1
                if n:
                    fails_in_row = 0
                else:
                    PUB["fail"] += 1; fails_in_row += 1
                    if fails_in_row >= 5:
                        _say(chat, "⚠️ Публикация остановлена: 5 неудач подряд. Проверьте права бота в канале (/menu → 📢 Каналы).")
                        break
                if (i + 1) % 25 == 0:
                    _say(chat, "📢 Опубликовано %d из %d…" % (i + 1, len(lst)))
                time.sleep(3.2)         # лимит Telegram: ~20 сообщений в минуту в один канал
            _say(chat, "%s Публикация в канал завершена: отправлено %d из %d%s. Заняло %d мин." % (
                "⏹" if PUB["stop"] else "✅", PUB["done"] - PUB["fail"], len(lst), (", ошибок %d" % PUB["fail"]) if PUB["fail"] else "",
                max(1, int((time.time() - t0) / 60))))
        except Exception:
            log.exception("publish_all")
            _say(chat, "❌ Публикация прервалась из-за ошибки. Опубликовано %d из %d." % (PUB["done"], len(lst)))
        finally:
            PUB["run"] = False
    threading.Thread(target=job, name="pub-all", daemon=True).start()
    return True, len(lst)


# ═════════════════════════ deep-link из канала: просмотр и заказ в боте ═════════════════════════
def _ship_opts(p):
    sh = ((p.get("preorder") or {}).get("ship")) or {}
    wt = (_preorder(p) or {}).get("weight") or 0
    return [(m, SHIP_NAME[m], round(float(sh[m]["price"]) * max(1.0, wt), 2), sh[m].get("term") or "", float(sh[m]["price"])) for m in ("air", "truck")
            if isinstance(sh.get(m), dict) and sh[m].get("price") is not None and wt > 0]


def claim_order(chat, token):
    """Заказ гостя → чат клиента. Возвращает заказ или None (токен неверный / уже использован)."""
    token = (token or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,32}", token):
        return None
    with _L:
        for r in _q("SELECT id FROM orders WHERE tg_id=0"):
            o = get_order(r["id"])
            if o and o.get("claim") == token:
                o["tg_id"] = int(chat)
                o.pop("claim", None)
                save_order(o)
                return o
    return None


def claim_start(chat, user, token):
    """/start c_<токен>: бот пишет «ваш заказ принят» + кнопка «Регистрация»."""
    o = claim_order(chat, token)
    if not o:
        return _say(chat, "Этот заказ уже привязан к Telegram или ссылка устарела. Если вы оформляли заказ — напишите в магазин.")
    _refresh_client(o, resend=False)
    save_order(o)
    try:
        _refresh_admins(o)
    except Exception:
        log.exception("claim admins")
    if o.get("installment"):
        _cr_intro(chat, o)


def _qo_cancel(chat):
    QO.pop(chat, None)


def reg_start(chat, user):
    """/start reg — кнопка «Регистрация» (мини-апп магазина откроется на экране «Привязать аккаунт»)."""
    site = _site_url()
    wa = lambda text, url: {"inline_keyboard": [[{"text": text, "web_app": {"url": url}}]]} if url.lower().startswith("https://") else None
    u = user_by_tg(chat)
    if u:
        return _say(chat, "✅ Этот Telegram уже привязан к магазину.%s" % (
            ("\nЛогин: <code>%s</code>" % _X["esc"](u["login"])) if u["login"] else ""), wa("🛍 Открыть магазин", site + "/") if site else None)
    mk = wa("📝 Регистрация", site + "/?reg=1") if site else None
    if not mk:
        return _say(chat, "Регистрация временно недоступна. Попробуйте позже.")
    return _say(chat, "👋 <b>Регистрация в KORVON.SHOP</b>\n\nНажмите кнопку «Регистрация» ниже, затем «Привязать» — аккаунт создастся из данных вашего Telegram, ничего заполнять не нужно. Телефон, адрес и пароль можно указать позже в профиле.", mk)


def deeplink(chat, user, arg):
    """/start p_<id> — открыть товар в мини-аппе; /start o_<id> — оформить заказ прямо в боте."""
    import catalog_sync
    if arg.startswith("c_"):
        return claim_start(chat, user, arg[2:])
    kind, pid = arg[0], arg[2:]
    p = catalog_sync.get_product(pid)
    if not p or p.get("active") is False or p.get("hidden"):
        return _say(chat, "Этот товар больше не доступен.")
    site = _site_url()
    wa = lambda text, url: {"inline_keyboard": [[{"text": text, "web_app": {"url": url}}]]} if url.lower().startswith("https://") else None
    if kind == "p":
        mk = wa("🛍 Открыть в магазине", "%s/?product=%s" % (site, pid)) if site else None
        return _say(chat, "<b>%s</b>\n💰 %s" % (_X["esc"](p.get("name") or ""), _money(p.get("price") or 0)), mk)
    QO[chat] = {"pid": pid, "size": None if p.get("sizes") else "", "color": None if p.get("colors") else "", "qty": None,
                "ship": None if _preorder(p) else ""}
    _qo_step(chat)


def _qo_step(chat):
    import catalog_sync
    st = QO.get(chat)
    if not st:
        return
    p = catalog_sync.get_product(st["pid"])
    if not p or (not _preorder(p) and ((p.get("stockQty") is not None and int(p.get("stockQty") or 0) < 1) or p.get("inStock") is False)):
        QO.pop(chat, None)
        return _say(chat, "😔 Этого товара сейчас нет в наличии.")
    esc = _X["esc"]
    po = _preorder(p)
    head = "🛒 <b>%s</b> — %s\n" % (esc(p.get("name") or ""), (("пачка %d шт. = %s" % (po["pack"], _money(po["packPrice"]))) if po else _money(_price(p, st["size"] or None))))
    cancel = [{"text": "✖️ Отмена", "callback_data": "so:qx"}]
    if st["size"] is None:
        rows = [[{"text": str(z), "callback_data": "so:qs:%d" % i}] for i, z in enumerate(p["sizes"])]
        return _say(chat, head + "Выберите размер:", {"inline_keyboard": rows + [cancel]})
    if st["color"] is None:
        rows = [[{"text": str(z), "callback_data": "so:qc:%d" % i}] for i, z in enumerate(p["colors"])]
        return _say(chat, head + "Выберите цвет:", {"inline_keyboard": rows + [cancel]})
    if st.get("ship") is None:
        opts = _ship_opts(p)
        if not opts:
            QO.pop(chat, None)
            return _say(chat, "Для этого товара доставка пока не настроена. Напишите в магазин.")
        rows = [[{"text": "%s %s — %s/кг%s" % (SHIP_ICON[m], lb, _money(_kg), (", " + tm) if tm else ""), "callback_data": "so:qh:%s" % m}] for m, lb, pr, tm, _kg in opts]
        return _say(chat, head + "Выберите доставку (за 1 пачку):", {"inline_keyboard": rows + [cancel]})
    if st["qty"] is None:
        mx = 5 if po else (min(5, int(p["stockQty"])) if p.get("stockQty") is not None else 5)
        row = [{"text": str(n), "callback_data": "so:qn:%d" % n} for n in range(1, max(1, mx) + 1)]
        return _say(chat, head + ("Сколько пачек?" if po else "Сколько штук?"), {"inline_keyboard": [row, cancel]})
    contact = st.get("contact")
    if not contact:
        u = user_by_tg(chat) or {}
        if u.get("phone") and u.get("address"):          # есть профиль с телефоном и адресом — берём оттуда
            contact = {"name": u.get("fio") or "", "phone": u["phone"], "address": u["address"]}
        else:                                             # гость: данные пишем прямо в чат
            st["waitContact"] = True
            return _say(chat, head + "Напишите ФИО, телефон и адрес доставки — каждое с новой строки.", {"inline_keyboard": [cancel]})
    st["contact"] = contact
    var = ", ".join(x for x in (("размер " + st["size"]) if st["size"] else "", ("цвет " + st["color"]) if st["color"] else "") if x)
    total = _price(p, st["size"] or None) * st["qty"]
    if st.get("ship"):
        so_ = [x for x in _ship_opts(p) if x[0] == st["ship"]]
        wt_ = (_preorder(p) or {}).get("weight") or 0
        total += (so_[0][4] * max(1.0, wt_ * st["qty"])) if so_ else 0
    _say(chat, "🧾 <b>Проверьте заказ</b>\n\n%s%s ×%d\n💰 Итого (с доставкой): <b>%s</b>\n\n👤 %s\n📞 %s\n📍 %s\n\nДанные заказа можно изменить в мини-приложении." % (
        esc(p.get("name") or ""), (" (%s)" % esc(var)) if var else "", st["qty"], _money(total), esc(contact.get("name") or ""), esc(contact.get("phone") or ""), esc(contact.get("address") or "—")),
        {"inline_keyboard": [[{"text": "✅ Подтвердить заказ", "callback_data": "so:qy"}], cancel]})


def _qo_contact(chat, text):
    """Гость пишет ФИО, телефон и адрес в чат (три строки). True — сообщение обработано."""
    st = QO.get(chat)
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    if len(lines) < 3:
        _say(chat, "Нужно три строки: ФИО, телефон и адрес — каждое с новой строки.")
        return True
    name, phone, address = lines[0][:80], lines[1][:30], " ".join(lines[2:])[:300]
    if len(name) < 3:
        _say(chat, "Укажите ФИО (первая строка).")
        return True
    if len(re.sub(r"\D", "", phone)) < 9:
        _say(chat, "Укажите номер телефона (вторая строка).")
        return True
    if len(address) < 5:
        _say(chat, "Укажите адрес доставки (третья строка).")
        return True
    st["contact"] = {"name": name, "phone": phone, "address": address}
    st["waitContact"] = False
    _qo_step(chat)
    return True


def _qo_cb(cb, act, arg, ans):
    import catalog_sync
    chat = cb["from"]["id"]
    st = QO.get(chat)
    if act == "qx":
        QO.pop(chat, None)
        return ans("Отменено")
    if not st:
        return ans("Сессия устарела — нажмите «Заказать» в канале ещё раз", True)
    p = catalog_sync.get_product(st["pid"])
    if not p:
        QO.pop(chat, None)
        return ans("Товар недоступен", True)
    try:
        if act == "qs":
            st["size"] = p["sizes"][int(arg)]
        elif act == "qc":
            st["color"] = p["colors"][int(arg)]
        elif act == "qh":
            if arg not in SHIP_NAME:
                raise ValueError
            st["ship"] = arg
        elif act == "qn":
            st["qty"] = max(1, min(99, int(arg)))
        elif act == "qy":
            if st["qty"] is None:
                return ans("Выберите количество", True)
            c = st.get("contact")
            if not c:
                return ans("Сначала укажите ФИО, телефон и адрес", True)
            code, res = create_order(chat, {"items": [{"productId": st["pid"], "qty": st["qty"], "size": st["size"] or None, "color": st["color"] or None}],
                                            "receive": "delivery", "payMethod": "cod", "shipMethod": st.get("ship") or None,
                                            "name": c["name"], "phone": c["phone"], "address": c["address"]})
            QO.pop(chat, None)
            if res.get("ok"):
                return ans("Заказ оформлен")      # статус «принят, ожидание» клиенту и карточку админу отправляет create_order
            _say(chat, "❌ " + (res.get("error") or "Не удалось оформить заказ"))
            return ans("Ошибка", True)
    except (IndexError, ValueError, KeyError):
        return ans("Не получилось, начните заново", True)
    ans("")
    _qo_step(chat)


# ═════════════════════════ HTTP-маршруты ═════════════════════════
def _need_user(headers):
    tgu, tg_id = _auth(headers)
    if tg_id and not tgu:               # клиент WhatsApp: вход по токену, имя и телефон — из профиля WhatsApp
        try:
            import wa_channel
            if wa_channel.is_wa(tg_id):
                tgu = wa_channel.pseudo_user(tg_id)
        except Exception:
            pass
    return tgu, tg_id


def handle(method, path, headers, raw):
    """Возвращает (код, dict). path без query."""
    if method == "GET" and path == "/api/health":
        n = _q("SELECT COUNT(*) c FROM users", one=True)["c"]
        m = _q("SELECT COUNT(*) c FROM orders", one=True)["c"]
        return 200, {"ok": True, "users": n, "orders": m, "backup": bool(SHOP_REPO and SHOP_TOKEN), "private": _ST["private"],
                     "bot": _X["bot_username"]()}
    if method == "GET" and path == "/api/site-config":
        cfg = get_site_fb()
        return (200, {"ok": True, "config": cfg}) if cfg else (200, {"ok": False})
    if method != "POST":
        return 404, {"ok": False, "error": "not found"}
    try:
        body = json.loads(raw or b"{}") if raw else {}
        if not isinstance(body, dict):
            raise ValueError
    except Exception:
        return 400, {"ok": False, "error": "bad json"}
    if path == "/api/wa-auth":                    # вход в мини-апп из WhatsApp по одноразовой ссылке
        import wa_channel
        return wa_channel.api_auth(body, make_token)

    tgu, tg_id = _need_user(headers)
    ip = headers.get("X-Forwarded-For", "").split(",")[0].strip() or "-"

    if path == "/api/login":                       # вход по логину/паролю вне Telegram
        login, pw = str(body.get("login") or "").strip(), str(body.get("password") or "")
        if _limited("login:%s:%s" % (ip, login.lower()), 8, 600):
            return 429, {"ok": False, "error": "Слишком много попыток, подождите 10 минут"}
        u = user_by_login(login)
        if not u or not u["ph"] or not hmac.compare_digest(u["ph"], _hash(pw, u["salt"])):
            return 401, {"ok": False, "error": "Неверный логин или пароль"}
        return 200, {"ok": True, "user": _public_user(u), "token": make_token(u["tg_id"])}

    if path == "/api/order" and not tg_id:         # гость на сайте / в приложении: без регистрации и без Telegram
        if _limited("gord:" + ip, 8, 3600):
            return 429, {"ok": False, "error": "Слишком много заказов с одного адреса, попробуйте позже"}
        return create_order(0, body)

    if not tg_id:
        return 401, {"ok": False, "error": "Откройте магазин из Telegram или WhatsApp либо войдите"}
    u = user_by_tg(tg_id)

    if path == "/api/order":                       # Telegram есть, аккаунта нет — тоже можно заказать
        if _limited("ord:%s" % tg_id, 20, 3600):
            return 429, {"ok": False, "error": "Слишком много заказов, попробуйте позже"}
        return create_order(tg_id, body)

    if path == "/api/me":
        try:
            is_adm = int(tg_id) in {int(x) for x in _X["admin_ids"]()}
        except Exception:
            is_adm = False
        if u:
            return 200, {"ok": True, "registered": True, "isAdmin": is_adm, "user": _public_user(u), "token": make_token(tg_id)}
        t = tgu or {}
        return 200, {"ok": True, "registered": False, "isAdmin": is_adm, "tg": {"id": tg_id, "first_name": t.get("first_name", ""), "last_name": t.get("last_name", ""),
                                                             "username": t.get("username", ""), "photo_url": t.get("photo_url", "")}}

    if path == "/api/register":                    # «Привязать»: из данных Telegram, без ФИО / телефона / адреса / пароля
        if not tgu:
            return 403, {"ok": False, "error": "Привязка доступна только из Telegram"}
        if u:
            return 409, {"ok": False, "error": "Этот Telegram уже привязан к аккаунту"}
        if _limited("reg:" + ip, 20, 3600):
            return 429, {"ok": False, "error": "Слишком много попыток"}
        login = str(body.get("login") or "").strip() or None
        pw = str(body.get("password") or "")
        phone = re.sub(r"[^\d+]", "", str(body.get("phone") or tgu.get("phone") or ""))
        address = str(body.get("address") or "").strip()[:300]
        tg_full = ("%s %s" % (tgu.get("first_name", ""), tgu.get("last_name", ""))).strip()
        fio = str(body.get("fio") or "").strip()[:80] or tg_full or tgu.get("username", "") or ("ID %s" % tg_id)
        if login and not re.fullmatch(r"[A-Za-z0-9_.@-]{3,32}", login):
            return 400, {"ok": False, "error": "Логин: 3–32 символа, латиница, цифры и _ . - @"}
        if pw and (len(pw) < 6 or not login):
            return 400, {"ok": False, "error": "Пароль не короче 6 символов и нужен логин"}
        if phone and len(re.sub(r"\D", "", phone)) < 9:
            return 400, {"ok": False, "error": "Укажите реальный номер телефона"}
        if login and user_by_login(login):
            return 409, {"ok": False, "error": "Такой логин уже занят"}
        salt = os.urandom(16).hex() if pw else None
        now = int(time.time())
        try:
            _q("INSERT INTO users(tg_id,login,salt,ph,fio,phone,address,tg_name,username,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (tg_id, login, salt, _hash(pw, salt) if pw else None, fio, phone, address, tg_full, tgu.get("username", ""), now, now), commit=True)
        except sqlite3.IntegrityError:
            return 409, {"ok": False, "error": "Логин уже занят или аккаунт уже есть"}
        _DIRTY.add("users")
        _X["say"](tg_id, "✅ <b>Аккаунт привязан к вашему Telegram.</b>\nИмя: %s\nЗаказы и их статусы приходят сюда и видны в приложении.\n\nТелефон, адрес, логин и пароль можно указать позже: Профиль → Редактировать." % _X["esc"](fio))
        return 200, {"ok": True, "user": _public_user(user_by_tg(tg_id)), "token": make_token(tg_id)}

    if path == "/api/admin/users":                   # вкладка «Пользователи» в админке: клиенты, привязавшиеся через Telegram
        if tg_id not in set(_X["admin_ids"]()):
            return 403, {"ok": False, "error": "Список клиентов бота виден только админу, открывшему магазин из Telegram."}
        rows = _q("SELECT u.*, (SELECT COUNT(*) FROM orders o WHERE o.tg_id=u.tg_id) AS orders_n FROM users u ORDER BY u.created DESC LIMIT 2000")
        return 200, {"ok": True, "users": [{"tg_id": r["tg_id"], "fio": r["fio"] or r["tg_name"] or "", "phone": r["phone"] or "", "address": r["address"] or "",
                                            "login": r["login"] or "", "username": r["username"] or "", "created": r["created"], "orders": r["orders_n"]} for r in rows]}

    if path == "/api/admin/publish":                 # кнопка «Публикация товаров» в админке сайта (только админ бота, вход из Telegram)
        if tg_id not in set(_X["admin_ids"]()):
            return 403, {"ok": False, "error": "Только для администратора бота. Откройте магазин из Telegram под админским аккаунтом."}
        ids = body.get("ids") if isinstance(body.get("ids"), list) else None
        ok, res = publish_all(tg_id, [str(x) for x in ids] if ids else None)
        return (200, {"ok": True, "total": res}) if ok else (409, {"ok": False, "error": res})

    if path == "/api/admin/catalog":                 # каталоги и подкаталоги из приложения (только админ)
        try:
            import bot_tools as _bt
        except Exception:
            return 503, {"ok": False, "error": "Инструменты бота не загружены"}
        if _limited("cat:%s" % tg_id, 60, 600):
            return 429, {"ok": False, "error": "Слишком много запросов, подождите минуту"}
        return _bt.api_catalog(tg_id, body)

    if path in ("/api/admin/product", "/api/admin/product/delete"):   # форма «Новый товар / Изменить» в админке сайта
        try:
            import bot_tools as _bt
        except Exception:
            return 503, {"ok": False, "error": "Инструменты бота не загружены"}
        if _limited("prod:%s" % tg_id, 60, 600):
            return 429, {"ok": False, "error": "Слишком много запросов, подождите минуту"}
        if path.endswith("/delete"):
            return _bt.api_delete_product(tg_id, body.get("id"))
        return _bt.api_save_product(tg_id, body)

    # админ работает в мини-аппе без записи в users: проверку прав делает сам маршрут (admin_ids)
    is_admin_call = path.startswith("/api/admin/") and tg_id in set(_X["admin_ids"]())
    if not u and not is_admin_call:
        return 403, {"ok": False, "error": "Сначала привяжите аккаунт"}

    if path == "/api/profile":
        sets, args = [], []
        if "login" in body:
            lg = str(body["login"]).strip()
            if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", lg):
                return 400, {"ok": False, "error": "Логин: 3–32 символа, латиница, цифры, _ . -"}
            ex = _q("SELECT tg_id FROM users WHERE login=? COLLATE NOCASE", (lg,), one=True)
            if ex and ex["tg_id"] != tg_id:
                return 409, {"ok": False, "error": "Этот логин уже занят"}
            sets.append("login=?"); args.append(lg)
        for k, lim in (("fio", 80), ("phone", 30), ("address", 300)):
            if k in body:
                sets.append("%s=?" % k)
                args.append(str(body[k]).strip()[:lim])
        if body.get("password"):
            if len(str(body["password"])) < 6:
                return 400, {"ok": False, "error": "Пароль не короче 6 символов"}
            salt = os.urandom(16).hex()
            sets += ["salt=?", "ph=?"]
            args += [salt, _hash(str(body["password"]), salt)]
        if sets:
            _q("UPDATE users SET %s, updated=? WHERE tg_id=?" % ",".join(sets), args + [int(time.time()), tg_id], commit=True)
            _DIRTY.add("users")
        return 200, {"ok": True, "user": _public_user(user_by_tg(tg_id))}

    if path == "/api/notify":
        _q("UPDATE users SET notify=?, updated=? WHERE tg_id=?", (1 if body.get("on") else 0, int(time.time()), tg_id), commit=True)
        _DIRTY.add("users")
        dm = True
        if body.get("on"):
            dm = _tg("sendMessage", chat_id=tg_id, text="🔔 Готово! Новинки магазина будут приходить сюда: фото, название, цена и кнопка «Посмотреть».") is not None
        return 200, {"ok": True, "notify": bool(body.get("on")), "dm": dm}

    if path == "/api/chat":                         # переписка клиента с магазином (в профиле)
        if not tg_id:
            return 401, {"ok": False, "error": "Войдите, чтобы видеть переписку"}
        st = CONV.get(tg_id) or {}
        return 200, {"ok": True, "messages": _chat_history(tg_id), "open": bool(st.get("open")), "oid": st.get("oid") or ""}
    if path == "/api/chat/send":                    # ответ клиента — только когда админ открыл разговор
        if not tg_id:
            return 401, {"ok": False, "error": "Войдите, чтобы писать в магазин"}
        text = str(body.get("text") or "").strip()
        if not text:
            return 400, {"ok": False, "error": "Пустое сообщение"}
        if _limited("chatsend:%s" % tg_id, 30, 600):
            return 429, {"ok": False, "error": "Слишком часто, подождите немного"}
        st = CONV.get(tg_id) or {}
        if not st.get("open"):
            return 409, {"ok": False, "error": "Разговор с магазином сейчас не открыт"}
        _conv_client(tg_id, {"text": text})
        return 200, {"ok": True, "messages": _chat_history(tg_id), "open": True, "oid": st.get("oid") or ""}
    if path == "/api/admin/stats":                  # сводка для аналитики админа: заказы из SQLite (мини-апп и бот)
        if tg_id not in set(_X["admin_ids"]()):
            return 403, {"ok": False, "error": "Только для администратора"}
        n_orders = sold = 0
        revenue = delivered = 0.0
        for r in _q("SELECT status, data FROM orders"):
            n_orders += 1
            try:
                o = json.loads(r["data"] or "{}")
            except Exception:
                o = {}
            if r["status"] == ST_CANCEL:
                continue
            tot = float(o.get("total") or 0)
            revenue += tot
            if r["status"] == ST_DONE:
                delivered += tot
            for it in (o.get("items") or []):
                try:
                    sold += int(it.get("qty") or 1)
                except Exception:
                    sold += 1
        customers = _q("SELECT COUNT(*) c FROM users", one=True)["c"]
        return 200, {"ok": True, "orders": n_orders, "sold": sold, "revenue": round(revenue, 2),
                     "deliveredRevenue": round(delivered, 2), "customers": customers}
    if path == "/api/admin/orders":                  # история заказов всех клиентов — в мини-аппе у админа
        if tg_id not in set(_X["admin_ids"]()):
            return 403, {"ok": False, "error": "Только для администратора"}
        out = []
        for r in _q("SELECT id FROM orders ORDER BY created DESC LIMIT 300"):
            o = get_order(r["id"])
            if o:
                pub = _public_order(o)
                pub.update(client={"name": o.get("name") or "", "phone": o.get("phone") or "", "address": o.get("address") or ""},
                           tgId=o.get("tg_id") or 0, warrantySent=bool(o.get("warrantySent")))
                out.append(pub)
        return 200, {"ok": True, "orders": out}

    if path == "/api/admin/warranty":                # гарантийный талон (PDF) — сохраняется в заказе (виден клиенту в приложении) и уходит в Telegram
        if tg_id not in set(_X["admin_ids"]()):
            return 403, {"ok": False, "error": "Только для администратора"}
        o = get_order(str(body.get("id") or ""))
        if not o:
            return 404, {"ok": False, "error": "Заказ не найден"}
        raw = str(body.get("pdf") or "")
        if "base64," in raw:
            raw = raw.split("base64,", 1)[1]
        try:
            pdf = base64.b64decode(raw, validate=True)
        except Exception:
            return 400, {"ok": False, "error": "Файл талона не прочитан"}
        if len(pdf) < 1000 or len(pdf) > 10_000_000:
            return 400, {"ok": False, "error": "Размер файла талона некорректный"}
        now = int(time.time())
        o["warrantyPdf"] = base64.b64encode(pdf).decode()   # клиент откроет талон в своей истории заказов
        o["warrantyAt"] = now
        bot_ok, bot_err = False, ""
        if o.get("tg_id"):
            try:
                r = requests.post("https://api.telegram.org/bot%s/sendDocument" % _X["token"],
                                  data={"chat_id": o["tg_id"], "caption": "📄 Ваш гарантийный талон по заказу №%s — гарантия 1 год." % o["id"]},
                                  files={"document": ("Гарантийный талон KORVON.SHOP.pdf", pdf, "application/pdf")}, timeout=90)
                try:
                    j = r.json()
                except Exception:
                    j = {}
                bot_ok = r.status_code == 200 and bool(j.get("ok"))
                bot_err = "" if bot_ok else str(j.get("description") or ("Telegram: код %s" % r.status_code))
            except Exception as e:
                log.exception("warranty send")
                bot_err = "нет связи с Telegram: %s" % str(e)[:160]
        else:
            bot_err = "клиент не привязал Telegram — талон доступен только в приложении"
        o["warrantyBot"] = {"ok": bot_ok, "error": bot_err}
        o["warrantySent"] = now
        save_order(o)
        return 200, {"ok": True, "bot": bot_ok, "botError": bot_err, "app": True}

    if path == "/api/order/warranty":                # клиент открывает свой талон в истории заказов
        o = get_order(str(body.get("id") or ""))
        if not o or o.get("tg_id") != tg_id:
            return 404, {"ok": False, "error": "Заказ не найден"}
        if not o.get("warrantyPdf"):
            return 404, {"ok": False, "error": "Талон ещё не готов"}
        return 200, {"ok": True, "pdf": "data:application/pdf;base64," + o["warrantyPdf"]}

    if path == "/api/orders":
        rows = _q("SELECT id FROM orders WHERE tg_id=? ORDER BY created DESC LIMIT 50", (tg_id,))
        return 200, {"ok": True, "orders": [_public_order(get_order(r["id"])) for r in rows]}

    if path in ("/api/order/received", "/api/order/cancel"):
        o = get_order(str(body.get("id")))
        if not o or o["tg_id"] != tg_id:
            return 404, {"ok": False, "error": "Заказ не найден"}
        if path.endswith("cancel"):
            ok, res = set_status(o["id"], ST_CANCEL, "client", "Отменён клиентом")
        else:
            ok, res = set_status(o["id"], ST_DONE if body.get("got", True) else ST_NOGOT, "client")
        return (200, {"ok": True, "order": _public_order(res)}) if ok else (409, {"ok": False, "error": res})

    return 404, {"ok": False, "error": "not found"}


# ═════════════════════════ резервная копия в приватный GitHub ═════════════════════════
def _gh(method, path, **kw):
    return requests.request(method, "https://api.github.com/repos/%s%s" % (SHOP_REPO, path),
                            headers={"Authorization": "Bearer " + SHOP_TOKEN, "Accept": "application/vnd.github+json"}, timeout=60, **kw)


def _is_private():
    if _ST["private"] is None:
        r = requests.get("https://api.github.com/repos/" + SHOP_REPO, headers={"Authorization": "Bearer " + SHOP_TOKEN}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError("репозиторий %s недоступен для токена (HTTP %s)" % (SHOP_REPO, r.status_code))
        _ST["private"] = bool(r.json().get("private"))
    return _ST["private"]


def _gh_put(path, content, msg):
    for attempt in (0, 1):
        sha = _SHA.get(path)
        if sha is None or attempt:
            g = _gh("GET", "/contents/%s" % path, params={"ref": SHOP_BRANCH})
            sha = g.json().get("sha") if g.status_code == 200 else None
        body = {"message": msg, "content": base64.b64encode(content).decode(), "branch": SHOP_BRANCH}
        if sha:
            body["sha"] = sha
        r = _gh("PUT", "/contents/%s" % path, json=body)
        if r.status_code in (200, 201):
            _SHA[path] = r.json()["content"]["sha"]
            _ST["commits"] += 1
            return
        _SHA.pop(path, None)
        if attempt:
            raise RuntimeError("GitHub %s: %s" % (r.status_code, r.text[:200]))


def _dump(key):
    if key == "users":
        return ("data/users.json", [dict(r) for r in _q("SELECT * FROM users ORDER BY tg_id")])
    if key == "meta":
        r = _q("SELECT v FROM meta WHERE k='seq'", one=True)
        return ("data/meta.json", {"seq": int(r["v"]) if r else 1000, "channels": get_channels(), "site_fb": get_site_fb()})
    mon = key.split(":", 1)[1]
    rows = [dict(r) for r in _q("SELECT * FROM orders ORDER BY created")]
    return ("data/orders-%s.json" % mon, [r for r in rows if _month(r["created"]) == mon])


def backup_now():
    if not (SHOP_REPO and SHOP_TOKEN):
        return
    if not _is_private():
        _X["notify"]("Репозиторий <code>%s</code> ПУБЛИЧНЫЙ. Резервная копия клиентов отключена, пока вы не сделаете его Private (Settings → Danger zone → Change visibility)." % SHOP_REPO,
                     key="pub", every=3600)
        return
    with _L:
        keys = list(_DIRTY)
        _DIRTY.clear()
    for k in keys:
        try:
            path, data = _dump(k)
            with _L:
                payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
            _gh_put(path, payload, "shop backup %s" % path)
            _ST["ok_at"], _ST["err"] = time.time(), ""
        except Exception as e:
            _DIRTY.add(k)
            _ST["err"] = str(e)[:300]
            log.warning("backup %s: %s", k, e)
            _X["notify"]("Резервная копия клиентов/заказов в GitHub не сохранилась: <code>%s</code>" % _X["esc"](str(e)[:300]), key="bk", every=1800)


def restore_if_empty():
    """Диск пустой (новый хостинг) — поднимаем клиентов и заказы из приватного репозитория."""
    if not (SHOP_REPO and SHOP_TOKEN):
        return
    if _q("SELECT COUNT(*) c FROM users", one=True)["c"] or _q("SELECT COUNT(*) c FROM orders", one=True)["c"]:
        return
    try:
        if not _is_private():
            return
        r = _gh("GET", "/contents/data", params={"ref": SHOP_BRANCH})
        if r.status_code != 200:
            return
        hdr = {"Authorization": "Bearer " + SHOP_TOKEN, "Accept": "application/vnd.github.raw+json"}
        for f in r.json():
            raw = requests.get("https://api.github.com/repos/%s/contents/%s" % (SHOP_REPO, f["path"]),
                               params={"ref": SHOP_BRANCH}, headers=hdr, timeout=90)
            if raw.status_code != 200:
                continue
            data = raw.json()
            _SHA[f["path"]] = f["sha"]
            if f["name"] == "users.json":
                for u in data:
                    _q("INSERT OR REPLACE INTO users(tg_id,login,salt,ph,fio,phone,address,tg_name,username,created,updated,notify) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       tuple(u.get(k) for k in ("tg_id", "login", "salt", "ph", "fio", "phone", "address", "tg_name", "username", "created", "updated")) + (int(u.get("notify") or 0),))
            elif f["name"].startswith("orders-"):
                for o in data:
                    _q("INSERT OR REPLACE INTO orders(id,tg_id,status,created,updated,data) VALUES(?,?,?,?,?,?)",
                       (o["id"], o["tg_id"], o["status"], o["created"], o["updated"], o["data"]))
            elif f["name"] == "meta.json":
                _q("INSERT OR REPLACE INTO meta(k,v) VALUES('seq',?)", (str(data.get("seq", 1000)),))
                if data.get("site_fb"):
                    _q("INSERT OR REPLACE INTO meta(k,v) VALUES('site_fb',?)", (json.dumps(data["site_fb"], ensure_ascii=False),))
                if data.get("channels"):
                    _q("INSERT OR REPLACE INTO meta(k,v) VALUES('channels',?)", (json.dumps(data["channels"], ensure_ascii=False),))
        with _L:
            _conn.commit()
        mx = _q("SELECT MAX(CAST(id AS INTEGER)) m FROM orders", one=True)["m"]
        cur = _q("SELECT v FROM meta WHERE k='seq'", one=True)
        if mx and (not cur or int(cur["v"]) < mx):
            _q("INSERT OR REPLACE INTO meta(k,v) VALUES('seq',?)", (str(mx),), commit=True)
        _ST["restored"] = _q("SELECT COUNT(*) c FROM users", one=True)["c"]
        log.info("Восстановлено из GitHub: клиентов %s", _ST["restored"])
        if _ST["restored"]:
            _X["notify"]("Данные клиентов и заказов восстановлены из GitHub: клиентов %s." % _ST["restored"], key="restore", every=0, icon="♻️")
    except Exception as e:
        log.exception("restore")
        _X["notify"]("Не удалось восстановить данные из GitHub: <code>%s</code>" % _X["esc"](str(e)[:300]), key="restore_err")


def _loop():
    while True:
        time.sleep(BACKUP_EVERY)
        try:
            if _DIRTY:
                backup_now()
        except Exception:
            log.exception("backup loop")


def report():
    try:
        n = _q("SELECT COUNT(*) c FROM users", one=True)["c"]
        m = _q("SELECT COUNT(*) c FROM orders", one=True)["c"]
    except Exception:
        return "🛒 Магазин: база недоступна"
    bk = "не настроена (SHOP_REPO)" if not SHOP_REPO else ("ПУБЛИЧНЫЙ репозиторий!" if _ST["private"] is False else
          ("ошибка: " + _ST["err"] if _ST["err"] else ("ок, коммитов %s" % _ST["commits"])))
    return "🛒 Магазин: клиентов %s, заказов %s\n💾 Резерв в GitHub: %s" % (n, m, bk)


def init(tg, say, esc, admin_ids, token, notify, db=None, bot_username=None):
    _X.update(tg=tg, say=say, esc=esc, admin_ids=admin_ids, token=token, notify=notify, db=db, bot_username=bot_username or (lambda: ""))
    _open()
    restore_if_empty()
    threading.Thread(target=_loop, name="shop-backup", daemon=True).start()
    threading.Thread(target=_conv_loop, name="shop-conv", daemon=True).start()
    log.info("shop_api: SQLite %s, backup=%s", DATA_DIR, SHOP_REPO or "выкл")
