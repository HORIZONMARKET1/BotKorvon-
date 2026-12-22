#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KORVON.SHOP — Telegram-бот (BotHost.ru).

1) Код подтверждения при регистрации: приложение открывает t.me/<бот>?start=v...,
   бот присылает 6-значный код и кладёт в Firestore tgSessions/<токен> {chatId, codeHash}.
   Приложение читает эту запись (браузер больше НЕ вызывает getUpdates).
   Токены n... (уведомления, курьер) — бот только записывает chatId, дальше всё делает приложение.
2) Оплата заказа: кнопка «Оплатить» → t.me/<бот>?start=pay_<orderId>.
   Бот присылает товары, итог и реквизиты → клиент шлёт чек → админу уходит чек
   с кнопками «Подтвердить / Отказ» → при подтверждении orders/<id>.paid = true, status = «Оплачено».

Запуск на любом хостинге: переменные можно задать в панели хостинга ИЛИ в файле .env рядом с bot.py
(ключ Firebase — в переменной FIREBASE_CREDENTIALS_JSON или файлом firebase.json рядом с bot.py).
Селфи на последнем шаге верификации делается ТОЛЬКО камерой внутри бота (Telegram Mini App), фото из галереи/чата не принимаются.
Для этого обязателен публичный https-адрес бота (PUBLIC_URL).

Переменные окружения (BotHost → Переменные):
  PUBLIC_URL                  (ОБЯЗАТЕЛЬНО для верификации) https-адрес бота, на нём открывается камера-Mini App
  BOT_TOKEN                   токен бота (тот же, что «Бот регистрации» в админке приложения)
  FIREBASE_CREDENTIALS_JSON   JSON сервисного аккаунта целиком (или его base64)
  ADMIN_IDS                   Telegram ID админов через запятую (необязательно: иначе берётся adminBotChatId из settings/main)
  CARD_NUMBER, CARD_BANK, PAY_PHONE   (необязательно, есть значения по умолчанию)
  SITE_URL                    адрес сайта/приложения (https://...) для кнопки «Смотреть на сайте» в рассылке о новых товарах
                              (необязательно: если не задан, берётся settings/main.siteUrl — его сохраняет приложение, когда его открывает админ)
  Обязательные подписки (каналы/группы/боты) админ настраивает в самом боте: команда /subs. CHANNEL_USERNAME — только стартовое значение списка.
  PROMO_GAP_MIN (20), PROMO_DAILY_MAX (5)   пауза между рассылками о товарах и максимум рассылок в день (необязательно)
"""
import base64, calendar, hashlib, hmac, html, json, logging, os, random, re, threading, time, traceback, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
import firebase_admin
from firebase_admin import credentials, firestore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("korvon-bot")

HERE = os.path.dirname(os.path.abspath(__file__))


def load_dotenv():
    """Хостинги без раздела переменных: читаем файл .env рядом с bot.py (строки вида ИМЯ=значение).
    Уже заданные переменные окружения не перезаписываются. Файл .env не должен попадать в GitHub (см. .gitignore)."""
    p = os.path.join(HERE, ".env")
    if not os.path.isfile(p):
        return
    with open(p, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            if k and k not in os.environ:
                os.environ[k] = v


load_dotenv()

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CARD = os.environ.get("CARD_NUMBER", "4444 8888 1227 1025").strip()
CARD_BANK_NAME = os.environ.get("CARD_BANK", "Alif").strip()  # название банка для реквизитов (BANK ниже — id чата KORVON.SHOP BANK)
PHONE = os.environ.get("PAY_PHONE", "+992 978 11 78 11").strip()
CUR = os.environ.get("CURRENCY", "TJS")
AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
AI_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5").strip()
PUBLIC_URL = (os.environ.get("PUBLIC_URL", "") or os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")).strip().rstrip("/")
if PUBLIC_URL:
    # Telegram принимает для кнопки Mini App только https://. Без схемы или с http:// кнопка отклоняется,
    # и бот после 7-го шага «молчит» — поэтому приводим адрес к https:// принудительно.
    PUBLIC_URL = "https://" + re.sub(r"^https?://", "", PUBLIC_URL, flags=re.I).rstrip("/")
# Селфи — только живая камера внутри бота (Mini App). Работает только при публичном https-адресе (PUBLIC_URL).
# Загрузка из галереи и фото, отправленные в чат, на этом шаге НЕ принимаются.
USE_WEBAPP = bool(PUBLIC_URL)
BANK = "horizon_bank"  # технический id чата в Firestore — не менять (иначе потеряются старые переписки)
DEFAULT_LIMIT = 500
PROVIDER = "Alif Корти Салом"      # значение, которое сайт пишет в заказ (кредит только через Alif)
PROVIDER_OLD = "KORVON.SHOP кредит"      # старые заказы, созданные до смены названия
PROVIDERS = [PROVIDER, PROVIDER_OLD]
CHANNEL = os.environ.get("CHANNEL_USERNAME", "horizonmarkettj").strip().lstrip("@")  # публичный канал для проверки подписки
CHANNEL_URL = "https://t.me/" + CHANNEL
POOL = ThreadPoolExecutor(max_workers=6)
BOT_USERNAME = ""
if not TOKEN:
    raise SystemExit("Не задан BOT_TOKEN")

raw = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
if not raw:
    # запасной вариант: файл ключа сервисного аккаунта рядом с bot.py (загрузите его на хостинг вручную, не в GitHub)
    for _name in ("firebase.json", "serviceAccount.json", "firebase-credentials.json"):
        _p = os.path.join(HERE, _name)
        if os.path.isfile(_p):
            with open(_p, encoding="utf-8") as _f:
                raw = _f.read().strip()
            break
if not raw:
    raise SystemExit("Не задан FIREBASE_CREDENTIALS_JSON (и нет файла firebase.json рядом с bot.py)")
if not raw.lstrip().startswith("{"):
    raw = base64.b64decode(raw).decode("utf-8")
firebase_admin.initialize_app(credentials.Certificate(json.loads(raw)))
db = firestore.client()

API = f"https://api.telegram.org/bot{TOKEN}/"
S = requests.Session()


def tg_real(method, _t=40, **p):
    try:
        r = S.post(API + method, json=p, timeout=_t)
        j = r.json()
    except Exception as e:
        log.warning("%s: %s", method, e)
        return None
    if j.get("ok"):
        return j["result"]
    if r.status_code == 429:
        time.sleep(min(int(j.get("parameters", {}).get("retry_after", 1)), 10))
        return tg_real(method, _t, **p)
    LAST_TG_ERR["text"] = "%s: %s" % (method, j.get("description"))
    log.warning("%s -> %s %s", method, r.status_code, j.get("description"))
    return None


try:
    import wa_channel as wa   # WhatsApp (Cloud API): без WA_TOKEN / WA_PHONE_ID выключен, бот работает как раньше
except Exception:
    wa = None
    log.exception("wa_channel не загружен")


def tg(method, _t=40, **p):
    """Все вызовы Telegram API идут сюда: клиентам WhatsApp они переводятся в WhatsApp, остальным уходят в Telegram."""
    if wa is not None and wa.enabled():
        return wa.tg(method, _t, **p)
    return tg_real(method, _t, **p)


_EDIT = threading.local()   # кнопка меню нажата: первый ответ боту правит это же сообщение, а не шлёт новое


def _edit_begin(cb):
    m = cb.get("message") or {}
    _EDIT.chat, _EDIT.mid, _EDIT.used = (m.get("chat") or {}).get("id"), m.get("message_id"), False


def _edit_end():
    _EDIT.chat = _EDIT.mid = None


def say(chat, text, **kw):
    mid = getattr(_EDIT, "mid", None)
    if mid and getattr(_EDIT, "chat", None) == chat and set(kw) <= {"reply_markup"}:
        _EDIT.mid = None            # правим только один раз за нажатие
        LAST_TG_ERR["text"] = ""
        er = tg("editMessageText", chat_id=chat, message_id=mid, text=text, parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=kw.get("reply_markup") or {"inline_keyboard": []})
        if er is not None or "not modified" in LAST_TG_ERR["text"]:
            _EDIT.used = True
            return er if isinstance(er, dict) else {"message_id": mid, "chat": {"id": chat}}
        # не вышло (например, это сообщение с фото) — отправим новым ниже
    r = tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True, **kw)
    if r is None and kw.get("reply_markup"):
        # Telegram отклонил сообщение с кнопкой — сообщаем админам (кроме случаев, когда клиент заблокировал бота)
        err = LAST_TG_ERR["text"]
        if not re.search(r"blocked|chat not found|deactivated|kicked", err, re.I):
            notify_admins("Telegram отклонил сообщение с кнопкой (чат <code>%s</code>):\n<code>%s</code>" % (chat, esc(err)), key="btn:" + err)
    return r


# ───────────── оповещения админов об ошибках ─────────────
LAST_TG_ERR = {"text": ""}
_alert_last = {}


def notify_admins(text, key=None, every=600, icon="⚠️"):
    """Сообщение админам. Никогда не бросает исключений; одинаковые (по key) — не чаще раза в `every` секунд."""
    try:
        key = key or text[:80]
        now = time.time()
        if every and now - _alert_last.get(key, 0) < every:
            return
        _alert_last[key] = now
        for a in sorted(set(admin_ids()) | set(kyc_admins())):
            try:
                if wa is not None and wa.is_wa(a):
                    tg("sendMessage", chat_id=a, text=("%s %s" % (icon, text))[:3900], parse_mode="HTML")
                    continue
                S.post(API + "sendMessage", json={"chat_id": a, "text": ("%s %s" % (icon, text))[:3900], "parse_mode": "HTML",
                                                  "disable_web_page_preview": True}, timeout=15)
            except Exception:
                pass
    except Exception:
        log.exception("notify_admins")


def report_exc(where):
    """Записать текущее исключение в лог и отправить админам (кратко)."""
    tb = traceback.format_exc().strip().splitlines()
    notify_admins("<b>Ошибка в боте</b> (%s):\n<code>%s</code>" % (esc(where), esc("\n".join(tb[-3:])[-900:])),
                  key="exc:%s:%s" % (where, tb[-1][:80]))


def _thread_hook(args):
    log.error("Упал поток %s: %s", getattr(args.thread, "name", "?"), args.exc_value)
    notify_admins("<b>Упал фоновый поток</b> <code>%s</code>:\n<code>%s</code>" % (esc(getattr(args.thread, "name", "?")), esc(str(args.exc_value)[:500])),
                  key="thr:%s" % args.exc_type)


threading.excepthook = _thread_hook


def bg(fn, *a):
    """Фоновая задача: ошибки не теряются, а попадают в лог и админам."""
    def run():
        try:
            fn(*a)
        except Exception:
            log.exception("bg %s", getattr(fn, "__name__", "?"))
            report_exc(getattr(fn, "__name__", "фоновая задача"))
    POOL.submit(run)


def esc(x):
    return html.escape(str(x if x is not None else ""))


def money(n):
    try:
        return f"{float(n):,.2f}".replace(",", " ").replace(".00", "") + f" {CUR}"
    except Exception:
        return f"{n} {CUR}"


def admin_ids():
    ids = [int(x) for x in re.split(r"[,\s]+", os.environ.get("ADMIN_IDS", "")) if re.fullmatch(r"-?\d+", x or "")]
    if not ids:
        try:
            v = (db.collection("settings").document("main").get().to_dict() or {}).get("adminBotChatId")
            if v and re.fullmatch(r"-?\d+", str(v)):
                ids = [int(v)]
        except Exception as e:
            log.warning("settings/main: %s", e)
    if wa is not None:
        ids = ids + [a for a in wa.admin_chats() if a not in ids]
    return ids


# ───────────── заказ ─────────────
def order_text(o):
    lines = []
    for i, it in enumerate(o.get("items") or [], 1):
        name = it.get("name") or it.get("title") or it.get("productName") or "Товар"
        qty = it.get("qty") or it.get("quantity") or 1
        extra = " ".join(str(it[k]) for k in ("size", "color") if it.get(k))
        price = it.get("price")
        lines.append(f"{i}. {esc(name)}{' (' + esc(extra) + ')' if extra else ''} × {qty}" + (f" — {money(float(price) * int(qty))}" if price is not None else ""))
    return "\n".join(lines) or "—"


def pay_instruction(o):
    return (
        f"🛒 <b>Ваш заказ</b>\n{order_text(o)}\n\n"
        f"💰 <b>Общий итог: {money(o.get('total', 0))}</b>\n\n"
        f"Оплатите на карту <code>{esc(CARD)}</code> <b>{esc(CARD_BANK_NAME)}</b> по номеру карты.\n"
        f"Алиф моби и DC City: <code>{esc(PHONE)}</code>\n\n"
        f"📸 После оплаты отправьте сюда <b>чек</b> (фото или файл)."
    )


# ───────────── /start ─────────────
def on_start(chat, user, arg):
    if price_lists and arg and price_lists.on_start(chat, user, arg):   # ссылка-приглашение t.me/бот?start=ПРОМОКОД
        return
    if arg == "reg" and shop_api:   # кнопка «Открыть Telegram» на сайте: регистрация клиента
        return shop_api.reg_start(chat, user)
    if arg[:2] in ("p_", "o_", "c_") and shop_api:   # «Посмотреть» / «Заказать» из канала; c_ — заказ гостя с сайта (привязка к чату)
        return shop_api.deeplink(chat, user, arg)
    if arg.startswith("pay_"):
        return start_pay(chat, user, arg[4:])
    if arg.startswith(("cr_", "kyc_")):   # «Оформить кредит» у заказа (kyc_ — старые ссылки)
        return credit_start(chat, user, arg.split("_", 1)[1])
    if arg and arg[0] in "vn":
        data = {"chatId": chat, "username": user.get("username") or "", "firstName": user.get("first_name") or "", "ts": int(time.time() * 1000)}
        if arg[0] == "v":
            code = str(random.SystemRandom().randint(100000, 999999))
            data["codeHash"] = hashlib.sha256(code.encode()).hexdigest()
            db.collection("tgSessions").document(arg).set(data)
            say(chat, f"Ваш код подтверждения регистрации KORVON.SHOP: <b>{code}</b>\n\nНикому не сообщайте этот код.")
        else:
            db.collection("tgSessions").document(arg).set(data)
        return
    site = (os.environ.get("SITE_URL", "") or "").strip().rstrip("/")
    if site and not site.lower().startswith("http"):
        site = "https://" + site
    kb = {"inline_keyboard": [[{"text": "🛍 Открыть магазин", "web_app": {"url": site}}]]} if site.lower().startswith("https://") else None
    say(chat, "👋 Добро пожаловать в <b>KORVON.SHOP</b>!\nОткройте магазин, зарегистрируйтесь и оформляйте заказы — статусы заказов будут приходить сюда." if kb else
        "👋 Добро пожаловать в <b>KORVON.SHOP</b>!\nЭтот бот присылает коды подтверждения, уведомления и принимает оплату заказов. Нажмите «Оплатить» в приложении, чтобы оплатить заказ.",
        **({"reply_markup": kb} if kb else {}))


def start_pay(chat, user, order_id):
    if not re.fullmatch(r"[A-Za-z0-9]{10,40}", order_id):
        return say(chat, "Заказ не найден.")
    snap = db.collection("orders").document(order_id).get()
    if not snap.exists:
        return say(chat, "Заказ не найден.")
    o = snap.to_dict()
    if o.get("paid") or o.get("status") == "Оплачено":
        return say(chat, "✅ Этот заказ уже оплачен. Спасибо!")
    if o.get("status") == "Отменён":
        return say(chat, "Этот заказ отменён.")
    db.collection("botChats").document(str(chat)).set({"orderId": order_id, "ts": int(time.time() * 1000)})
    db.collection("botPayments").document(order_id).set({"chatId": chat, "status": "awaiting", "username": user.get("username") or ""}, merge=True)
    say(chat, pay_instruction(o))


# ───────────── чек ─────────────
def on_receipt(m):
    chat = m["chat"]["id"]
    st = db.collection("botChats").document(str(chat)).get().to_dict() or {}
    oid = st.get("orderId")
    if not oid:
        return say(chat, "Сначала нажмите «Оплатить» у заказа в приложении — я пришлю реквизиты.")
    o = (db.collection("orders").document(oid).get().to_dict()) or {}
    if o.get("paid"):
        return say(chat, "✅ Этот заказ уже оплачен.")
    pref = db.collection("botPayments").document(oid)
    cur = pref.get().to_dict() or {}
    if cur.get("status") == "review":
        return say(chat, "⏳ Чек уже на проверке. Пожалуйста, подождите.")
    if m.get("photo"):
        kind, fid = "photo", m["photo"][-1]["file_id"]
    elif m.get("document"):
        kind, fid = "document", m["document"]["file_id"]
    else:
        return say(chat, "Отправьте чек фото или файлом 📸")
    u = m.get("from") or {}
    who = f"@{u['username']}" if u.get("username") else (u.get("first_name") or "")
    caption = (
        f"💳 <b>Новый чек об оплате</b>\n"
        f"Заказ: <code>{esc(oid)}</code>\n"
        f"Клиент: {esc(o.get('clientName'))} {esc(o.get('clientPhone'))}\nTelegram: {esc(who)}\n\n"
        f"{order_text(o)}\n\n💰 <b>Итого: {money(o.get('total', 0))}</b>"
    )
    markup = {"inline_keyboard": [[{"text": "✅ Подтвердить", "callback_data": f"ok:{oid}"}, {"text": "❌ Отказ", "callback_data": f"no:{oid}"}]]}
    sent = []
    for a in admin_ids():
        r = tg("sendPhoto" if kind == "photo" else "sendDocument", chat_id=a, caption=caption, parse_mode="HTML", reply_markup=markup, **{kind: fid})
        if r:
            sent.append({"chat": a, "msg": r["message_id"]})
    if not sent:
        return say(chat, "Не удалось передать чек администратору. Попробуйте чуть позже.")
    pref.set({"status": "review", "chatId": chat, "fileId": fid, "fileType": kind, "adminMsgs": sent, "receiptAt": int(time.time() * 1000)}, merge=True)
    say(chat, "⏳ Пожалуйста, подождите — платёж в процессе.\nЭто займёт 1–5 минут.")


# ───────────── решение админа ─────────────
@firestore.transactional
def claim(tx, ref, new_status, admin):
    d = ref.get(transaction=tx).to_dict() or {}
    if d.get("status") != "review":
        return None
    tx.update(ref, {"status": new_status, "decidedBy": admin, "decidedAt": int(time.time() * 1000)})
    return d


def on_callback(cb):
    if (cb.get("data") or "") == "subchk":
        return on_subcheck(cb)  # кнопка «Я подписался» доступна любому клиенту
    uid = cb["from"]["id"]
    act, _, oid = (cb.get("data") or "").partition(":")
    if act == "cr":                 # кнопки вопросов клиента по кредиту Alif
        return credit_callback(cb, oid)
    if act in ("cra", "crn", "crm"):   # решение админа по заявке Alif
        return credit_admin(cb, act, oid)
    if act == "bt" and bot_tools:   # меню/товары/каталоги: админ и продавцы (роль проверяет bot_tools)
        _edit_begin(cb)             # навигация по меню идёт в ОДНОМ сообщении
        try:
            return bot_tools.callback(cb, oid)
        finally:
            _edit_end()
    if act == "pr" and price_lists:   # прайс-листы: «Показать ещё» — всем, управление — админу (проверяет сам модуль)
        _edit_begin(cb)
        try:
            return price_lists.callback(cb, oid)
        finally:
            _edit_end()
    if act in ("crs", "crx", "crr") and shop_api:   # рассрочка Alif в заказе магазина: кнопки клиента и администратора (shop_api.py)
        return shop_api.credit_callback(cb, act, oid)
    if act == "so" and shop_api:    # заказы магазина: Принят / Отправлено / Получил / Не получил (права проверяет shop_api)
        if oid.split(":")[0] in ("chl", "cha", "chd", "chx", "pba", "fbl", "fba", "fbd"):   # каналы и Firebase — тоже в одном сообщении
            _edit_begin(cb)
        try:
            return shop_api.callback(cb, oid)
        finally:
            _edit_end()
    kyc_acts = ("kok", "kno", "kback", "kr", "ip")
    allowed = (set(admin_ids()) | set(kyc_admins())) if act in kyc_acts else set(admin_ids())
    if uid not in allowed:
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Только для администратора", show_alert=True)
    if act in ("sm", "sa", "sd", "sdy", "sx", "sk"):
        return subs_callback(cb, act, oid)
    if act == "kok":
        return kyc_decide(cb, True, oid)
    if act == "kno":
        return kyc_reasons(cb, oid)
    if act == "kback":
        return kyc_back(cb, oid)
    if act == "kr":
        code, _, oid2 = oid.partition(":")
        return kyc_decide(cb, False, oid2, code)
    if act == "ip":
        return installment_paid(cb, oid)
    if act not in ("ok", "no") or not oid:
        return tg("answerCallbackQuery", callback_query_id=cb["id"])
    ref = db.collection("botPayments").document(oid)
    d = claim(db.transaction(), ref, "approved" if act == "ok" else "rejected", uid)
    if d is None:
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Уже обработано", show_alert=True)
    client = d.get("chatId")
    if act == "ok":
        db.collection("orders").document(oid).update({"paid": True, "status": "Оплачено", "paidVia": "telegram", "paidAt": firestore.SERVER_TIMESTAMP})
        db.collection("botChats").document(str(client)).delete()
        say(client, "✅ <b>Покупка завершена!</b>\nОплата получена, ваш заказ оплачен. Спасибо за покупку в KORVON.SHOP! 🎉")
        mark = f"✅ Подтверждено ({esc(cb['from'].get('first_name'))})"
    else:
        say(client, "❌ <b>Платёж не подтверждён.</b>\nЕсли вы оплатили, отправьте чек ещё раз или свяжитесь с магазином.")
        ref.update({"status": "awaiting"})
        mark = f"❌ Отказано ({esc(cb['from'].get('first_name'))})"
    for a in d.get("adminMsgs") or []:
        tg("editMessageReplyMarkup", chat_id=a["chat"], message_id=a["msg"], reply_markup={"inline_keyboard": [[{"text": mark, "callback_data": "done"}]]})
    tg("answerCallbackQuery", callback_query_id=cb["id"], text="Готово")



# ═══════════════ KORVON.SHOP КРЕДИТ: верификация, чат KORVON.SHOP BANK, ИИ-автоответчик ═══════════════
def safe(t):
    return str(t or "").replace("<", "‹").replace(">", "›")


def bank_post(client_id, text, actions=None):
    cid = "_".join(sorted([client_id, BANK]))
    ref = db.collection("chats").document(cid)
    msg = {"senderId": BANK, "text": safe(text), "read": False, "createdAt": firestore.SERVER_TIMESTAMP}
    if actions:
        msg["actions"] = actions
    ref.collection("messages").add(msg)
    ref.set({"clientId": client_id, "sellerId": BANK, "updatedAt": firestore.SERVER_TIMESTAMP,
             "lastMessageText": safe(text)[:120], "lastMessageHasImage": False,
             "lastMessageSenderId": BANK, "lastMessageAt": firestore.SERVER_TIMESTAMP}, merge=True)


def credit_summary(o):
    items = "\n".join("• %s × %s" % (safe(it.get("name") or "Товар"), it.get("qty") or 1) for it in (o.get("items") or [])) or "—"
    total = float(o.get("total") or 0)
    markup = float(o.get("installmentMarkup") or 0)
    rate = o.get("installmentRate") or 0
    parts = int(o.get("installmentParts") or 1)
    per = float(o.get("installmentPerPayment") or total)
    term = o.get("installmentTerm") or "—"
    pay = ("Платёж каждый месяц: %s (%d × %s)" % (money(per), parts, money(per))) if parts > 1 else ("Один платёж: %s" % money(total))
    return ("Выбранный товар:\n%s\n\nСрок: %s\nПроцент: %s%% (наценка %s)\nСумма товара: %s\nИтого с процентом: %s\n%s"
            % (items, term, rate, money(markup), money(total - markup), money(total), pay))


def user_info(uid):
    try:
        return db.collection("users").document(uid).get().to_dict() or {}
    except Exception:
        return {}


_seen_orders = set()


def process_credit_order(oid):
    if oid in _seen_orders:
        return
    _seen_orders.add(oid)
    ref = db.collection("orders").document(oid)
    o = ref.get().to_dict() or {}
    if o.get("bankNotified") or o.get("installmentProvider") not in PROVIDERS:
        return
    cid = o.get("clientId")
    if not cid or cid == "guest":   # гостям окно «Оформить кредит» показывает сайт сразу после заказа
        return
    ref.update({"bankNotified": True, "creditStatus": "awaiting_form"})
    link = "https://t.me/%s?start=cr_%s" % (BOT_USERNAME, oid)
    bank_post(cid, "🏦 KORVON.SHOP BANK\nЧтобы оформить кредит Alif, нажмите кнопку ниже: бот задаст несколько вопросов.\n\n" + credit_summary(o),
              actions=[{"type": "kyc", "label": "Оформить кредит", "url": link}])


# ═══════════════ КРЕДИТ ALIF: вопросы в боте (вместо верификации) ═══════════════
def _cb(text, data, style=None):
    b = {"text": text, "callback_data": data}
    if style:
        b["style"] = style   # primary — синяя, success — зелёная, danger — красная
    return b


def _site_https():
    s = (os.environ.get("SITE_URL", "") or "").strip().rstrip("/")
    s = ("https://" + s) if s and not s.lower().startswith("http") else s
    return s if s.lower().startswith("https://") else ""


def _cr_ask_alif(chat):
    say(chat, "💳 У вас есть карта <b>Alif</b>?",
        reply_markup={"inline_keyboard": [[_cb("✅ Да", "cr:a1", "success"), _cb("❌ Нет", "cr:a0", "danger")]]})


def _cr_ask_korti(chat):
    say(chat, "📘 Есть ли у вас <b>Корти Салом</b> и брали ли вы кредит раньше?",
        reply_markup={"inline_keyboard": [
            [_cb("Корти Салом есть, кредит первый раз", "cr:k1", "primary")],
            [_cb("Есть, брал кредит много раз", "cr:k2", "success")],
            [_cb("Корти Салом нет", "cr:k0", "danger")]]})


def _cr_ask_phone(chat):
    say(chat, "📱 Укажите ваш мобильный телефон, чтобы мы могли связаться с вами.\nНажмите «Отправить мой номер» или напишите номер.",
        reply_markup={"keyboard": [[{"text": "📱 Отправить мой номер", "request_contact": True}]],
                      "resize_keyboard": True, "one_time_keyboard": True})


def _cr_ask_alif_no(chat):
    say(chat, "🔢 Укажите номер вашего <b>Alif</b> банка (телефон, к которому привязан Alif).",
        reply_markup={"remove_keyboard": True})


def _cr_decline(chat, oid, code):
    db.collection("creditSessions").document(str(chat)).delete()
    db.collection("orders").document(oid).update({"creditStatus": "declined", "creditRejectReason": code})
    if code == "no_alif":
        return say(chat, "Извините, мы оформим рассрочку через банк Alif. Если у вас нет Alif банка, мы не можем оформить на вас кредит.\n\n"
                         "Вы можете выбрать другой способ оплаты в приложении.")
    return say(chat, "Извините, мы не можем оформить на вас кредит, так как у вас нет Корти Салом.\n\n"
                     "Вы можете выбрать другой способ оплаты в приложении.")


def credit_start(chat, user, oid):
    """/start cr_<orderId> — кнопка «Оформить кредит» на сайте (и в уведомлении банка)."""
    ref = db.collection("orders").document(oid)
    o = ref.get().to_dict() or {}
    if o.get("installmentProvider") not in PROVIDERS:
        return say(chat, "Заявка на кредит не найдена.")
    if o.get("creditStatus") in ("review", "approved"):
        return say(chat, "Ваша заявка уже %s." % ("на проверке" if o.get("creditStatus") == "review" else "одобрена"))
    mine = list(db.collection("users").where("telegramChatId", "==", chat).limit(1).stream())
    if not mine:   # новый клиент: сначала регистрация и привязка Telegram к сайту
        site = _site_https()
        mk = {"inline_keyboard": [[{"text": "📝 Зарегистрироваться", "url": site + "/?reg=1"}]]} if site else None
        return say(chat, "🏦 Чтобы оформить кредит Alif, сначала зарегистрируйтесь в KORVON.SHOP и подключите свой Telegram к аккаунту.\n\n"
                         "После этого снова нажмите «Оформить кредит» у заказа.", **({"reply_markup": mk} if mk else {}))
    uid = mine[0].id
    cur = o.get("clientId")
    if cur != uid:
        if cur not in (None, "", "guest"):
            return say(chat, "Этот заказ оформлен на другой аккаунт.")
        ref.update({"clientId": uid})   # гостевой заказ переходит к новому аккаунту
    db.collection("creditSessions").document(str(chat)).set(
        {"orderId": oid, "clientId": uid, "step": "alif", "data": {}, "updatedAt": int(time.time() * 1000)})
    say(chat, "🏦 <b>Оформление кредита Alif</b>\n\n" + credit_summary(o) + "\n\nОтвечайте кнопками и текстом. Отмена: /cancel")
    _cr_ask_alif(chat)


def credit_callback(cb, key):
    chat = cb["message"]["chat"]["id"]
    ref = db.collection("creditSessions").document(str(chat))
    sess = ref.get().to_dict() or {}
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    if not sess:
        return say(chat, "Этот вопрос уже неактуален. Чтобы продолжить, нажмите «Оформить кредит» у заказа.")
    oid, step = sess.get("orderId"), sess.get("step")
    data = sess.get("data") or {}
    now = int(time.time() * 1000)
    if step == "alif" and key == "a1":
        ref.update({"step": "korti", "updatedAt": now})
        return _cr_ask_korti(chat)
    if step == "alif" and key == "a0":
        return _cr_decline(chat, oid, "no_alif")
    if step == "korti" and key in ("k1", "k2"):
        data["history"] = "first" if key == "k1" else "many"
        ref.update({"step": "phone", "data": data, "updatedAt": now})
        return _cr_ask_phone(chat)
    if step == "korti" and key == "k0":
        return _cr_decline(chat, oid, "no_korti")


def credit_message(m, sess):
    chat = m["chat"]["id"]
    step = sess.get("step")
    ref = db.collection("creditSessions").document(str(chat))
    data = sess.get("data") or {}
    text = (m.get("text") or "").strip()
    now = int(time.time() * 1000)
    if step == "phone":
        raw = (m.get("contact") or {}).get("phone_number") or text
        digits = re.sub(r"\D", "", raw)
        if not 9 <= len(digits) <= 15:
            return say(chat, "Введите номер телефона, например +992 900 00 00 00, или нажмите «Отправить мой номер».")
        data["phone"] = "+" + digits
        ref.update({"step": "alif_no", "data": data, "updatedAt": now})
        return _cr_ask_alif_no(chat)
    if step == "alif_no":
        digits = re.sub(r"\D", "", text)
        if not 9 <= len(digits) <= 15:
            return say(chat, "Введите номер вашего Alif банка, например +992 900 00 00 00.")
        data["alifNumber"] = "+" + digits
        return _cr_finish(chat, sess, data)
    return say(chat, "Пожалуйста, ответьте кнопкой под вопросом.")


def _cr_finish(chat, sess, data):
    oid, cid = sess["orderId"], sess.get("clientId")
    db.collection("creditSessions").document(str(chat)).delete()
    o = db.collection("orders").document(oid).get().to_dict() or {}
    u = user_info(cid)
    db.collection("creditApplications").document(oid).set({
        "orderId": oid, "clientId": cid, "chatId": chat, "status": "review",
        "kortiSalom": data.get("history"), "phone": data.get("phone"), "alifNumber": data.get("alifNumber"),
        "fio": u.get("fio") or "", "ts": int(time.time() * 1000)})
    db.collection("orders").document(oid).update({"creditStatus": "review"})
    say(chat, "⏳ Ваши данные проверяются, пожалуйста подождите. Мы сообщим результат здесь.")
    hist = {"first": "есть, кредит первый раз", "many": "есть, брал кредит много раз"}.get(data.get("history"), "—")
    cap = ("🏦 <b>Заявка на кредит Alif</b>\nЗаказ: <code>%s</code>\nКлиент: %s\nТелефон: %s\nНомер Alif: %s\nКорти Салом: %s\n\n%s") % (
        esc(oid), esc(u.get("fio") or o.get("clientName") or "—"), esc(data.get("phone")), esc(data.get("alifNumber")), esc(hist),
        esc(credit_summary(o)))
    markup = {"inline_keyboard": [
        [_cb("✅ Одобрить", "cra:" + oid, "success"), _cb("❌ Отказ", "crn:" + oid, "danger")],
        [_cb("✉️ Написать клиенту", "crm:" + oid)]]}
    for a in sorted(set(kyc_admins()) | set(admin_ids())):
        tg("sendMessage", chat_id=a, text=cap, parse_mode="HTML", reply_markup=markup)


def credit_admin(cb, act, oid):
    uid = cb["from"]["id"]
    if uid not in (set(kyc_admins()) | set(admin_ids())):
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Только для администратора", show_alert=True)
    app_ref = db.collection("creditApplications").document(oid)
    app = app_ref.get().to_dict() or {}
    if act == "crm":   # админ пишет клиенту через бота: его следующие сообщения уходят клиенту
        db.collection("creditRelay").document(str(uid)).set({"clientChat": app.get("chatId"), "orderId": oid,
                                                              "ts": int(time.time() * 1000)})
        say(uid, "✉️ Пишите сообщение клиенту — оно уйдёт ему через бота. Закрыть переписку: /cancel")
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Напишите сообщение")
    if app.get("status") != "review":
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Уже обработано", show_alert=True)
    o = db.collection("orders").document(oid).get().to_dict() or {}
    if act == "cra":
        app_ref.update({"status": "approved", "decidedBy": uid})
        db.collection("orders").document(oid).update({"creditStatus": "approved", "status": "Новый"})
        sched = credit_approved(oid, o)
        say(app["chatId"], "✅ <b>Заявка на кредит Alif одобрена!</b>\n\n" + esc(credit_summary(o)) +
            "\n\n📅 <b>График платежей:</b>\n" + esc(schedule_text(sched)) + "\n\nМы напомним о каждом платеже заранее.")
        mark = "✅ Одобрено"
    else:
        app_ref.update({"status": "rejected", "decidedBy": uid})
        db.collection("orders").document(oid).update({"creditStatus": "rejected"})
        say(app["chatId"], "❌ К сожалению, заявка на рассрочку Alif отклонена. Вы можете выбрать другой способ оплаты в приложении.")
        mark = "❌ Отказано"
    tg("editMessageReplyMarkup", chat_id=cb["message"]["chat"]["id"], message_id=cb["message"]["message_id"],
       reply_markup={"inline_keyboard": [[{"text": mark, "callback_data": "done"}]]})
    tg("answerCallbackQuery", callback_query_id=cb["id"], text="Готово")


def credit_relay_send(chat, m, rl):
    """Текст админа уходит клиенту заявки. True — сообщение обработано."""
    target = rl.get("clientChat")
    if not target:
        return False
    text = (m.get("text") or "").strip()
    if not text:
        say(chat, "Отправьте текст сообщения. Закрыть переписку: /cancel")
        return True
    say(target, "💬 <b>Сообщение от KORVON.SHOP:</b>\n" + esc(text))
    say(chat, "✅ Отправлено клиенту. Продолжайте или /cancel — закрыть переписку.")
    return True


KYC_ORDER = ["fio", "dob", "work", "phone1", "phone2", "pass_front", "pass_back", "selfie"]
KYC_Q = {
    "fio": "1️⃣ Введите ваше <b>ФИО</b> полностью:",
    "dob": "2️⃣ Введите <b>дату рождения</b> (ДД.ММ.ГГГГ):",
    "work": "3️⃣ Укажите <b>место работы</b>:",
    "phone1": "4️⃣ Введите <b>первый дополнительный номер телефона</b>:",
    "phone2": "5️⃣ Введите <b>второй дополнительный номер телефона</b>:",
    "pass_front": "6️⃣ Отправьте <b>фото паспорта — передняя сторона</b> (страница с фото):",
    "pass_back": "7️⃣ Отправьте <b>фото паспорта — обратная сторона</b>:",
}


def selfie_markup():
    return {"inline_keyboard": [[{"text": "📸 Сфотографировать", "web_app": {"url": PUBLIC_URL + "/selfie"}}]]}


SELFIE_TEXT = ("✅ Паспорт принят.\n\n8️⃣ Последний шаг — <b>селфи</b>.\n"
               "Нажмите кнопку «Сфотографировать» — камера откроется прямо в боте. "
               "Сделайте фото своего лица (при хорошем освещении, без очков и головного убора), проверьте его и нажмите «Отправить».\n\n"
               "⚠️ Фото из галереи или отправленные в чат на этом этапе не принимаются — только снимок с камеры.")


def kyc_ask(chat, step):
    if step != "selfie":
        return say(chat, KYC_Q[step])
    if not USE_WEBAPP:
        log.error("PUBLIC_URL не задан — камера-Mini App недоступна, селфи пройти нельзя")
        notify_admins("<b>Верификация остановлена на селфи:</b> не задан PUBLIC_URL (https-адрес бота), камера не может открыться.\n"
                      "Задайте PUBLIC_URL на BotHost.", key="miniapp_btn")
        return say(chat, "✅ Паспорт принят.\n\nКамера для селфи временно недоступна. Мы уже сообщили администратору — "
                         "попробуйте чуть позже: напишите /continue.")
    r = say(chat, SELFIE_TEXT, reply_markup=selfie_markup())
    if not r:
        log.error("Не удалось отправить кнопку Mini App. PUBLIC_URL=%r — проверьте, что это https://ваш-домен", PUBLIC_URL)
        notify_admins("<b>Верификация: кнопка камеры не отправилась.</b>\nPUBLIC_URL = <code>%s</code>\n"
                      "Проверьте, что адрес https:// и открывается из интернета." % esc(PUBLIC_URL), key="miniapp_btn")
        say(chat, "Не удалось открыть камеру. Попробуйте позже: напишите /continue.")
    return r


def kyc_start(chat, user, oid):
    o = (db.collection("orders").document(oid).get().to_dict()) or {}
    if o.get("installmentProvider") not in PROVIDERS:
        return say(chat, "Заявка не найдена.")
    if user_info(o.get("clientId")).get("creditVerified"):
        return say(chat, "✅ Вы уже верифицированы — повторно проходить не нужно.")
    if o.get("creditStatus") in ("review", "approved"):
        return say(chat, "Ваша заявка уже %s." % ("на проверке" if o.get("creditStatus") == "review" else "одобрена"))
    db.collection("kycSessions").document(str(chat)).set({"orderId": oid, "clientId": o.get("clientId"), "step": "fio", "data": {}, "username": user.get("username") or "",
                                                            "updatedAt": int(time.time() * 1000), "remind": 0})
    say(chat, "🏦 <b>Верификация KORVON.SHOP BANK</b>\nОтвечайте на вопросы по одному. Отмена: /cancel")
    kyc_ask(chat, "fio")


def kyc_message(m, sess):
    chat = m["chat"]["id"]
    step = sess["step"]
    text = (m.get("text") or "").strip()
    data = sess.get("data") or {}
    ref = db.collection("kycSessions").document(str(chat))
    if step == "selfie":
        # селфи принимается только из камеры Mini App; фото/файлы/текст в чате отклоняем
        if m.get("photo") or m.get("document"):
            say(chat, "❌ Фото из галереи или из чата не принимаются. Нужен снимок с камеры — нажмите «Сфотографировать» ниже.")
        return kyc_ask(chat, "selfie")
    if step in ("pass_front", "pass_back"):
        fid = None
        if m.get("photo"):
            fid = m["photo"][-1]["file_id"]
        elif m.get("document") and str(m["document"].get("mime_type", "")).startswith("image/"):
            fid = m["document"]["file_id"]
        if not fid:
            return say(chat, "Отправьте именно фото паспорта 📷")
        data[step] = fid
    else:
        if not text:
            return say(chat, "Напишите ответ текстом.")
        if step == "fio" and len(text.split()) < 2:
            return say(chat, "Введите ФИО полностью (фамилия, имя, отчество).")
        if step == "dob":
            try:
                age = (datetime.now() - datetime.strptime(text, "%d.%m.%Y")).days / 365.25
            except ValueError:
                return say(chat, "Формат даты: ДД.ММ.ГГГГ, например 25.04.1995")
            if not (18 <= age <= 80):
                return say(chat, "Кредит доступен клиентам от 18 лет.")
        if step in ("phone1", "phone2"):
            digits = re.sub(r"\D", "", text)
            if not 9 <= len(digits) <= 15:
                return say(chat, "Введите номер телефона, например +992 900 00 00 00")
            if step == "phone2" and digits == re.sub(r"\D", "", data.get("phone1", "")):
                return say(chat, "Второй номер должен отличаться от первого.")
        data[step] = text
    nxt = KYC_ORDER[KYC_ORDER.index(step) + 1]
    ref.update({"data": data, "step": nxt, "updatedAt": int(time.time() * 1000), "remind": 0})
    kyc_ask(chat, nxt)


def send_bytes_photo(chat, jpeg, caption, markup=None):
    if wa is not None and wa.is_wa(chat):
        return wa.send_photo_bytes(chat, jpeg, caption, markup)
    p = {"chat_id": chat, "caption": caption, "parse_mode": "HTML"}
    if markup:
        p["reply_markup"] = json.dumps(markup)
    try:
        r = S.post(API + "sendPhoto", data=p, files={"photo": ("selfie.jpg", jpeg, "image/jpeg")}, timeout=60).json()
        return r.get("result")
    except Exception as e:
        log.warning("sendPhoto: %s", e)


def kyc_finalize(uid, jpeg, selfie_fid=None):
    """Завершение верификации: селфи пришло либо байтами (Mini App), либо file_id фото из чата (без Mini App)."""
    ref = db.collection("kycSessions").document(str(uid))
    sess = ref.get().to_dict() or {}
    if sess.get("step") != "selfie":
        return False
    if not jpeg and not selfie_fid:
        return False
    oid, d = sess["orderId"], sess.get("data") or {}
    o = db.collection("orders").document(oid).get().to_dict() or {}
    ref.delete()
    db.collection("orders").document(oid).update({"creditStatus": "review"})
    db.collection("kycApplications").document(oid).set({"clientId": sess.get("clientId"), "chatId": uid, "status": "review", "data": {k: v for k, v in d.items() if not k.startswith("pass_")}, "ts": int(time.time() * 1000)})
    say(uid, "✅ Ваша заявка принята и проверяется модератором.\nЭто может занять около 2–3 часов. Мы сообщим результат здесь.")
    cap = ("🏦 <b>Заявка на кредит KORVON.SHOP</b>\nЗаказ: <code>%s</code>\nКлиент: %s %s\n\n"
           "ФИО: %s\nДата рождения: %s\nМесто работы: %s\nТелефон 1: %s\nТелефон 2: %s\n\n%s") % (
        esc(oid), esc(o.get("clientName")), esc(o.get("clientPhone")), esc(d.get("fio")), esc(d.get("dob")), esc(d.get("work")),
        esc(d.get("phone1")), esc(d.get("phone2")), esc(credit_summary(o)))
    markup = {"inline_keyboard": [[{"text": "✅ Подтвердить", "callback_data": "kok:" + oid}, {"text": "❌ Отказ", "callback_data": "kno:" + oid}]]}
    fid = selfie_fid
    for a in (kyc_admins()):
        tg("sendMediaGroup", chat_id=a, media=[{"type": "photo", "media": d.get("pass_front")}, {"type": "photo", "media": d.get("pass_back")}])
        if fid:
            tg("sendPhoto", chat_id=a, photo=fid, caption=cap[:1024], parse_mode="HTML", reply_markup=markup)
        else:
            r = send_bytes_photo(a, jpeg, cap[:1024], markup)
            if r:
                fid = r["photo"][-1]["file_id"]
    return True


def kyc_admins():
    ids = [int(x) for x in re.split(r"[,\s]+", os.environ.get("KYC_ADMIN_IDS", "")) if re.fullmatch(r"-?\d+", x or "")]
    return ids or admin_ids()


REJECT_REASONS = {
    "photo": "Фото паспорта нечёткое или обрезано. Переснимите документ при хорошем освещении: должны быть видны все данные и края страницы.",
    "face": "Лицо на селфи не совпадает с фото в паспорте. Сделайте новое селфи при хорошем освещении, без очков и головного убора.",
    "expired": "Паспорт недействителен или срок его действия истёк. Нужен действующий паспорт.",
    "data": "Данные в анкете неверны или не совпадают с паспортом. Проверьте ФИО, дату рождения и номера телефонов.",
    "other": None,
}
REASON_BTN = {"photo": "📷 Плохое фото паспорта", "face": "🙂 Лицо не совпадает", "expired": "📕 Паспорт просрочен",
              "data": "✏️ Неверные данные", "other": "❌ Без причины"}
REASON_SHORT = {"photo": "фото паспорта", "face": "лицо", "expired": "паспорт", "data": "данные"}


def kyc_markup(oid):
    return {"inline_keyboard": [[{"text": "✅ Подтвердить", "callback_data": "kok:" + oid}, {"text": "❌ Отказ", "callback_data": "kno:" + oid}]]}


def _kyc_guard(cb):
    if cb["from"]["id"] not in kyc_admins():
        tg("answerCallbackQuery", callback_query_id=cb["id"], text="Только для администратора", show_alert=True)
        return False
    return True


def kyc_reasons(cb, oid):
    """Админ нажал «Отказ» — просим выбрать причину (клиент получит её в сообщении)."""
    if not _kyc_guard(cb):
        return
    d = db.collection("kycApplications").document(oid).get().to_dict() or {}
    if d.get("status") != "review":
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Уже обработано", show_alert=True)
    rows = [[{"text": REASON_BTN[k], "callback_data": "kr:%s:%s" % (k, oid)}] for k in ("photo", "face", "expired", "data", "other")]
    rows.append([{"text": "↩️ Назад", "callback_data": "kback:" + oid}])
    tg("editMessageReplyMarkup", chat_id=cb["message"]["chat"]["id"], message_id=cb["message"]["message_id"], reply_markup={"inline_keyboard": rows})
    tg("answerCallbackQuery", callback_query_id=cb["id"], text="Выберите причину отказа")


def kyc_back(cb, oid):
    if not _kyc_guard(cb):
        return
    tg("editMessageReplyMarkup", chat_id=cb["message"]["chat"]["id"], message_id=cb["message"]["message_id"], reply_markup=kyc_markup(oid))
    tg("answerCallbackQuery", callback_query_id=cb["id"])


def kyc_decide(cb, ok, oid, reason=None):
    if not _kyc_guard(cb):
        return
    app = db.collection("kycApplications").document(oid)
    d = app.get().to_dict() or {}
    if d.get("status") != "review":
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Уже обработано", show_alert=True)
    code = reason if reason in REJECT_REASONS else "other"
    upd = {"status": "approved" if ok else "rejected", "decidedBy": cb["from"]["id"]}
    if not ok:
        upd["rejectReason"] = code
    app.update(upd)
    o = db.collection("orders").document(oid).get().to_dict() or {}
    cid, chat = d.get("clientId"), d.get("chatId")
    if ok:
        u_upd = {"creditVerified": True}
        if not user_info(cid).get("creditLimit"):
            u_upd["creditLimit"] = DEFAULT_LIMIT
        db.collection("users").document(cid).update(u_upd)
        db.collection("orders").document(oid).update({"creditStatus": "approved", "status": "Новый"})
        sched = credit_approved(oid, o)
        sched_txt = schedule_text(sched)
        txt = "✅ Ваша заявка на кредит успешно принята!\n\n" + credit_summary(o) + "\n\n📅 График платежей:\n" + sched_txt + "\n\nМы напомним о каждом платеже заранее."
        say(chat, "✅ <b>Ваша заявка на кредит успешно принята!</b>\n\n" + esc(credit_summary(o)) + "\n\n📅 <b>График платежей:</b>\n" + esc(sched_txt) + "\n\nМы напомним о каждом платеже заранее.")
        bank_post(cid, txt)
        mark = "✅ Подтверждено"
    else:
        db.collection("orders").document(oid).update({"creditStatus": "rejected", "creditRejectReason": code})
        link = "https://t.me/%s?start=kyc_%s" % (BOT_USERNAME, oid)
        why = REJECT_REASONS[code]
        msg = "❌ К сожалению, заявка на кредит отклонена."
        plain = msg
        if why:
            msg += "\n\n<b>Причина:</b> " + esc(why)
            plain += "\n\nПричина: " + why
        msg += "\n\nВы можете пройти верификацию заново или выбрать другой способ оплаты."
        plain += "\n\nВы можете пройти верификацию заново или выбрать другой способ оплаты."
        say(chat, msg, reply_markup={"inline_keyboard": [[{"text": "🔁 Пройти верификацию заново", "url": link}]]})
        bank_post(cid, plain, actions=[{"type": "kyc", "label": "Пройти верификацию заново", "url": link}])
        mark = "❌ Отказано" + (" · " + REASON_SHORT[code] if code in REASON_SHORT else "")
    tg("editMessageReplyMarkup", chat_id=cb["message"]["chat"]["id"], message_id=cb["message"]["message_id"], reply_markup={"inline_keyboard": [[{"text": mark, "callback_data": "done"}]]})
    tg("answerCallbackQuery", callback_query_id=cb["id"], text="Готово")


# ---------- ИИ-автоответчик KORVON.SHOP BANK в чате приложения ----------
AI_SYSTEM = """Ты — виртуальный ассистент KORVON.SHOP BANK, финансового сервиса магазина KORVON.SHOP (Таджикистан). Отвечай клиенту в чате вежливо, коротко и по делу, на языке клиента (русский, таджикский или узбекский). Без markdown и HTML, только обычный текст, можно эмодзи.
Условия рассрочки «Alif Корти Салом»: срок 1 неделя — без процентов (для сумм до 500 TJS); 3, 6 и 12 месяцев — наценка по ставке, которую задаёт администратор (точная ставка указана в заказе клиента). Лимита нет. Оформление: клиент нажимает «Оформить кредит» у заказа, бот спрашивает карту Alif, Корти Салом и номера телефонов; заявку проверяет администратор (обычно в течение 2–3 часов). После одобрения клиент платит равными ежемесячными платежами.
Отвечай на любые вопросы клиента: по кредиту используй факты выше и данные клиента ниже, на остальные — просто помоги по-человечески. Если не знаешь точного ответа (например, про товар, доставку или личные данные) — честно скажи об этом и предложи написать продавцу или администратору. Ничего не выдумывай про условия и не обещай одобрение кредита."""


def ai_reply(cid, history):
    u = user_info(cid)
    orders = []
    try:
        for d in db.collection("orders").where("clientId", "==", cid).where("installmentProvider", "in", PROVIDERS).limit(5).stream():
            o = d.to_dict()
            orders.append("- заказ %s: %s, срок %s, итого %s, статус кредита: %s" % (d.id[:6], ", ".join(str(i.get("name")) for i in o.get("items") or [])[:120], o.get("installmentTerm"), money(o.get("total", 0)), o.get("creditStatus")))
    except Exception as e:
        log.warning("orders ctx: %s", e)
    ctx = "\n\nДанные клиента: имя %s; верификация %s.\nЕго заявки:\n%s" % (
        u.get("fio") or "—", "пройдена" if u.get("creditVerified") else "не пройдена", "\n".join(orders) or "нет")
    msgs = []
    for role, text in history:
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + text
        else:
            msgs.append({"role": role, "content": text})
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    if not msgs:
        return None
    r = requests.post("https://api.anthropic.com/v1/messages", timeout=60,
                      headers={"x-api-key": AI_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                      json={"model": AI_MODEL, "max_tokens": 500, "system": AI_SYSTEM + ctx, "messages": msgs})
    j = r.json()
    if r.status_code != 200:
        log.warning("AI error %s %s", r.status_code, j)
        notify_admins("ИИ-ответчик KORVON.SHOP BANK не работает: HTTP %s\n<code>%s</code>" % (r.status_code, esc(str(j)[:300])), key="ai", every=1800)
        return None
    return "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text").strip()


_answered = set()


def answer_chat(chat_id):
    ref = db.collection("chats").document(chat_id)
    docs = list(ref.collection("messages").order_by("createdAt", direction=firestore.Query.DESCENDING).limit(12).stream())
    if not docs:
        return
    last = docs[0].to_dict()
    if last.get("senderId") == BANK or docs[0].id in _answered:
        return
    ts = last.get("createdAt")
    if ts and time.time() - ts.timestamp() > 900:
        return
    _answered.add(docs[0].id)
    cid = (ref.get().to_dict() or {}).get("clientId")
    hist = [("assistant" if d.to_dict().get("senderId") == BANK else "user", d.to_dict().get("text") or "[клиент отправил фото]") for d in reversed(docs)]
    try:
        ans = ai_reply(cid, hist)
    except Exception:
        log.exception("ai_reply")
        report_exc("ИИ-ответчик")
        ans = None
    bank_post(cid, ans or "Спасибо за сообщение! Сейчас я не могу ответить автоматически — оператор KORVON.SHOP BANK ответит вам в ближайшее время.")


def on_chats(docs, changes, read_time):
    for ch in changes:
        if ch.type.name == "REMOVED":
            continue
        if (ch.document.to_dict() or {}).get("lastMessageSenderId") not in (None, BANK):
            bg(answer_chat, ch.document.id)


def on_orders(docs, changes, read_time):
    for ch in changes:
        if ch.type.name != "REMOVED":
            d = ch.document.to_dict() or {}
            if d.get("installmentProvider") in PROVIDERS and not d.get("bankNotified"):
                bg(process_credit_order, ch.document.id)


# ---------- веб-сервер: страница селфи (Telegram Mini App) ----------
SELFIE_HTML = """<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<script src="https://telegram.org/js/telegram-web-app.js"></script><title>Селфи</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0f0b1f;color:#fff;font-family:system-ui,sans-serif;text-align:center;padding:16px}
h3{margin:4px 0 8px}p{opacity:.85;min-height:20px;margin:6px 0 12px}
.box{position:relative;width:100%;max-width:420px;margin:0 auto;aspect-ratio:3/4;border-radius:18px;overflow:hidden;background:#000}
.box video,.box img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;transform:scaleX(-1)}.box img{display:none}
.row{display:flex;gap:10px;max-width:420px;margin:16px auto 0}
button{flex:1;padding:16px;border:0;border-radius:14px;background:#7b2ff7;color:#fff;font-size:17px;font-weight:700}
button.sec{background:#2a2358}button:disabled{opacity:.5}
</style></head>
<body><h3>Селфи для верификации</h3><p id="m">Разрешите доступ к камере и держите лицо в кадре</p>
<div class="box"><video id="v" autoplay playsinline muted></video><img id="p" alt=""></div>
<div class="row"><button id="shot" disabled>📸 Сфотографировать</button><button id="retake" class="sec" style="display:none">Переснять</button><button id="send" style="display:none">Отправить</button></div>
<script>
const tgw=window.Telegram.WebApp;tgw.ready();tgw.expand();
const v=document.getElementById('v'),p=document.getElementById('p'),m=document.getElementById('m'),shot=document.getElementById('shot'),retake=document.getElementById('retake'),send=document.getElementById('send');
let data=null;
function mode(captured){v.style.display=captured?'none':'block';p.style.display=captured?'block':'none';shot.style.display=captured?'none':'';retake.style.display=captured?'':'none';send.style.display=captured?'':'none';}
if(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia){
navigator.mediaDevices.getUserMedia({video:{facingMode:'user'},audio:false}).then(s=>{v.srcObject=s;shot.disabled=false;m.textContent='Держите лицо в кадре и нажмите «Сфотографировать»'}).catch(()=>{m.textContent='Нет доступа к камере. Разрешите камеру в настройках Telegram и откройте снова.'});
}else{m.textContent='Камера недоступна. Обновите Telegram.'}
shot.onclick=()=>{if(!v.videoWidth){m.textContent='Камера ещё не готова, подождите секунду';return}
const c=document.createElement('canvas'),k=Math.min(1,900/Math.max(v.videoWidth,v.videoHeight));c.width=v.videoWidth*k;c.height=v.videoHeight*k;c.getContext('2d').drawImage(v,0,0,c.width,c.height);
data=c.toDataURL('image/jpeg',.85);p.src=data;mode(true);m.textContent='Проверьте фото и нажмите «Отправить»'};
retake.onclick=()=>{data=null;mode(false);m.textContent='Держите лицо в кадре и нажмите «Сфотографировать»'};
send.onclick=async()=>{if(!data)return;send.disabled=true;retake.disabled=true;m.textContent='Отправка…';
try{const r=await fetch('/selfie',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({initData:tgw.initData,waTicket:new URLSearchParams(location.search).get('wa')||'',image:data})});const j=await r.json();
if(j.ok){m.textContent='✅ Отправлено';setTimeout(()=>tgw.close(),700)}else{m.textContent=j.error||'Ошибка';send.disabled=false;retake.disabled=false}}
catch(e){m.textContent='Нет связи, попробуйте ещё раз';send.disabled=false;retake.disabled=false}};
</script></body></html>"""


def init_user(init):
    d = dict(urllib.parse.parse_qsl(init or "", keep_blank_values=True))
    h = d.pop("hash", None)
    chk = "\n".join("%s=%s" % (k, d[k]) for k in sorted(d))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not h or not hmac.compare_digest(hmac.new(secret, chk.encode(), hashlib.sha256).hexdigest(), h):
        return None
    if time.time() - int(d.get("auth_date", 0)) > 86400:
        return None
    return json.loads(d["user"])["id"]


class Web(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _api(self, method):
        """Магазин: клиенты и заказы (shop_api.py). CORS открыт — авторизация идёт заголовком, а не cookie."""
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
            # сохранение товара с фото (base64) — крупнее обычных запросов; большое тело принимаем только с заголовком авторизации
            lim = 14_000_000 if (self.path.startswith(("/api/admin/product", "/api/admin/warranty")) and self.headers.get("Authorization")) else 200_000
            raw = self.rfile.read(n) if 0 < n <= lim else b""
            if shop_api is None:
                code, res = 503, {"ok": False, "error": "shop api off"}
            else:
                code, res = shop_api.handle(method, self.path.split("?")[0], self.headers, raw)
        except Exception:
            log.exception("api")
            report_exc("API магазина")
            code, res = 500, {"ok": False, "error": "Ошибка сервера"}
        b = json.dumps(res, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path.split("?")[0] == "/wa" and wa is not None:
            code, text = wa.verify(self.path)
            return self._send(code, text, "text/plain")
        if self.path.startswith("/api/"):
            return self._api("GET")
        if self.path.split("?")[0] == "/selfie":
            return self._send(200, SELFIE_HTML, "text/html")
        self._send(200, "ok", "text/plain")

    def do_POST(self):
        if self.path.split("?")[0] == "/wa" and wa is not None:
            n = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(n) if 0 < n <= 3_000_000 else b""
            wa.webhook(raw, self.headers.get("X-Hub-Signature-256", ""))
            return self._send(200, "ok", "text/plain")   # WhatsApp ждёт быстрый ответ 200
        if self.path.startswith("/api/"):
            return self._api("POST")
        try:
            n = int(self.headers.get("Content-Length", 0))
            if self.path != "/selfie" or n > 8_000_000:
                return self._send(400, json.dumps({"ok": False, "error": "bad request"}))
            body = json.loads(self.rfile.read(n))
            uid = init_user(body.get("initData")) or (wa.ticket_chat(body.get("waTicket")) if wa is not None and body.get("waTicket") else None)
            if not uid:
                return self._send(403, json.dumps({"ok": False, "error": "Ошибка авторизации"}))
            jpeg = base64.b64decode(body["image"].split(",", 1)[1])
            if len(jpeg) < 5000 or jpeg[:2] != b"\xff\xd8":
                return self._send(400, json.dumps({"ok": False, "error": "Снимок не получился, сделайте фото ещё раз"}))
            if not kyc_finalize(uid, jpeg):
                return self._send(409, json.dumps({"ok": False, "error": "Сначала ответьте на вопросы в боте"}))
            self._send(200, json.dumps({"ok": True}))
        except Exception:
            log.exception("web")
            report_exc("страница селфи /selfie")
            self._send(500, json.dumps({"ok": False, "error": "Ошибка сервера"}))


def start_background():
    global BOT_USERNAME
    me = tg("getMe") or {}
    BOT_USERNAME = me.get("username", "")
    port = int(os.environ.get("PORT", "8080"))
    try:
        threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", port), Web).serve_forever, daemon=True).start()
    except OSError as e:
        # порт занят или недоступен на хостинге — бот всё равно работает (без страницы селфи)
        log.warning("Веб-сервер не запущен на порту %s: %s", port, e)
    log.info("Web :%s, public=%s, bot=@%s, AI=%s", port, PUBLIC_URL or "—", BOT_USERNAME, "on" if AI_KEY else "off")
    start_watchers()
    tg("setMyCommands", commands=[
        {"command": "status", "description": "Статус заявки и ближайший платёж"},
        {"command": "continue", "description": "Продолжить верификацию"},
        {"command": "cancel", "description": "Отменить верификацию или оплату"},
        {"command": "menu", "description": "Меню администратора / продавца"},
        {"command": "help", "description": "Помощь"}])
    threading.Thread(target=scheduler, name="scheduler", daemon=True).start()
    threading.Thread(target=promo_loop, name="promo", daemon=True).start()
    try:  # публикация каталога на GitHub Pages (экономия лимитов Firestore), см. catalog_sync.py
        import catalog_sync
        catalog_sync.start(db, notify=notify_admins, reply=say)
    except Exception:
        log.exception("catalog_sync не запущен")


# ═══════════════ УВЕДОМЛЕНИЯ О ЗАКАЗЕ, ГРАФИК И НАПОМИНАНИЯ РАССРОЧКИ, КОМАНДЫ ═══════════════
TZ = timezone(timedelta(hours=5))  # Таджикистан: UTC+5, без перехода на летнее время


def add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def fmt_date(iso):
    try:
        return date.fromisoformat(iso).strftime("%d.%m.%Y")
    except Exception:
        return str(iso)


def build_schedule(o, base_ms):
    """График платежей рассрочки: считаем от дня одобрения. Неделя — один платёж через 7 дней, иначе — ежемесячно."""
    base = datetime.fromtimestamp(base_ms / 1000, TZ).date()
    total = float(o.get("total") or 0)
    parts = max(int(o.get("installmentParts") or 1), 1)
    per = float(o.get("installmentPerPayment") or 0)
    if "недел" in str(o.get("installmentTerm") or "").lower():
        return [{"n": 1, "due": (base + timedelta(days=7)).isoformat(), "amount": per or total}]
    amt = per or round(total / parts, 2)
    return [{"n": i, "due": add_months(base, i).isoformat(), "amount": amt} for i in range(1, parts + 1)]


def schedule_text(sched):
    return "\n".join("%d) %s — %s" % (x["n"], fmt_date(x["due"]), money(x["amount"])) for x in sched)


def credit_approved(oid, o):
    base = int(time.time() * 1000)
    sched = build_schedule(o, base)
    db.collection("orders").document(oid).update({"creditApprovedAt": base, "installmentSchedule": sched, "installmentPaid": 0, "reminders": {}})
    return sched


def client_chat(cid, oid=None):
    """Telegram-чат клиента: из профиля (если уведомления включены) или из его заявки на кредит."""
    if not cid or cid == "guest":
        return None
    u = user_info(cid)
    if u.get("telegramChatId") and u.get("telegramNotifyEnabled") is not False:
        return u["telegramChatId"]
    if oid:
        try:
            return (db.collection("kycApplications").document(oid).get().to_dict() or {}).get("chatId")
        except Exception:
            return None
    return None


# ---------- статусы заказа → сообщение клиенту в Telegram ----------
NOTIFY_STATUS = {
    "Новый": "📥 Заказ №{n} принят! Мы уже начали его обработку.",
    "Ожидает оформления рассрочки": "🏦 Заказ №{n}: ждём оформления рассрочки. Мы напишем, как только она будет подтверждена.",
    "Оплачено": "✅ Заказ №{n}: оплата получена. Скоро соберём ваш заказ.",
    "Собран": "📦 Заказ №{n} собран и скоро отправится к вам.",
    "В пути": "🚚 Заказ №{n} в пути.",
    "У курьера": "🛵 Заказ №{n} у курьера — скоро будет у вас!",
    "Доставлен": "🎉 Заказ №{n} доставлен. Спасибо за покупку в KORVON.SHOP!",
    "Отменён": "❌ Заказ №{n} отменён. Если это ошибка — напишите нам в чат приложения.",
}
_ord_status = {}


def on_all_orders(docs, changes, read_time):
    first = not _ord_status and not getattr(on_all_orders, "ready", False)
    for ch in changes:
        if ch.type.name == "REMOVED":
            continue
        od = ch.document.to_dict() or {}
        st = od.get("status") or "Новый"
        prev = _ord_status.get(ch.document.id)
        _ord_status[ch.document.id] = st
        if (not od.get("stockApplied") and od.get("createdAt") and od["createdAt"] >= stock_since()) or \
                (od.get("stockApplied") and st == "Отменён" and not od.get("stockRestored")):
            bg(order_stock, ch.document.id, od)
        if first:
            continue  # при запуске не рассылаем про уже существующие заказы
        if st != prev and st in NOTIFY_STATUS:
            bg(notify_order_status, ch.document.id, st)
    on_all_orders.ready = True


# ---------- остатки по заказам: списывает бот (товары лежат в GitHub-каталоге) ----------
_STOCK_SINCE = [None]


def stock_since():
    """Заказы старше этого момента (импортированные из старой базы) остатки не трогают."""
    if _STOCK_SINCE[0] is None:
        ref = db.collection("settings").document("botStock")
        d = ref.get().to_dict() or {}
        if not d.get("since"):
            d["since"] = datetime.now(timezone.utc)
            ref.set({"since": d["since"]}, merge=True)
        _STOCK_SINCE[0] = d["since"]
    return _STOCK_SINCE[0]


@firestore.transactional
def _claim_flag(tx, ref, field):
    d = ref.get(transaction=tx).to_dict() or {}
    if d.get(field):
        return None
    tx.update(ref, {field: True})
    return d


def order_stock(oid, o):
    import catalog_sync
    if not catalog_sync.STATE["loaded"]:
        return
    st = o.get("status") or "Новый"
    ref = db.collection("orders").document(oid)
    items = [(str(it.get("productId")), int(it.get("qty") or 0)) for it in (o.get("items") or []) if isinstance(it, dict) and it.get("productId")]
    qty = {}
    for pid, q in items:
        qty[pid] = qty.get(pid, 0) + q
    if o.get("stockApplied"):
        if st == "Отменён" and not o.get("stockRestored") and _claim_flag(db.transaction(), ref, "stockRestored") is not None:
            for pid, q in qty.items():
                catalog_sync.apply_stock(pid, -q, o.get("soldDayKey"))
        return
    created = o.get("createdAt")
    if not created or created < stock_since():
        return
    if _claim_flag(db.transaction(), ref, "stockApplied") is None:
        return
    if st == "Отменён":
        ref.update({"stockRestored": True})
        return
    for pid, q in qty.items():
        res = catalog_sync.apply_stock(pid, q, o.get("soldDayKey"))
        if not res:
            continue
        name, left, short = res
        if short:
            notify_admins("Заказ №%s: товара «%s» заказали %d, на складе было меньше (не хватило %d). Остаток теперь 0." % (oid[-5:].upper(), esc(name), q, short), key="short:%s:%s" % (oid, pid), every=0)
        elif left == 0:
            notify_admins("Товар «%s» закончился (остаток 0)." % esc(name), key="zero:%s" % pid, every=3600, icon="📦")


def notify_watchers(pid, kind, p, old):
    """Цена снизилась / товар снова в наличии → Telegram тем, кто подписан на товар на сайте (priceWatch / stockNotify)."""
    field = "priceWatch" if kind == "price" else "stockNotify"
    base = (os.environ.get("SITE_URL", "") or "").strip()
    if not base:
        try:
            base = (db.collection("settings").document("main").get().to_dict() or {}).get("siteUrl") or ""
        except Exception:
            base = ""
    if kind == "price":
        text = "💸 <b>Цена снизилась!</b>\n%s: %s → %s" % (esc(p.get("name")), money(old.get("price")), money(p.get("price")))
    else:
        text = "📦 <b>Товар снова в наличии!</b>\n%s — %s" % (esc(p.get("name")), money(p.get("price")))
    markup = {"inline_keyboard": [[{"text": "🌐 Открыть на сайте", "url": "%s%sproduct=%s" % (base, "&" if "?" in base else "?", pid)}]]} if base.startswith("http") else None
    for d in db.collection("users").where(field, "array_contains", pid).stream():
        u = d.to_dict() or {}
        target = (u.get("priceTargets") or {}).get(pid) if kind == "price" else None
        if target and float(p.get("price") or 0) > float(target):
            continue
        chat = u.get("telegramChatId")
        if chat and u.get("telegramNotifyEnabled") is not False:
            say(chat, text, **({"reply_markup": markup} if markup else {}))
        d.reference.update({field: firestore.ArrayRemove([pid])})


def notify_order_status(oid, st):
    ref = db.collection("orders").document(oid)
    o = ref.get().to_dict() or {}
    if (o.get("status") or "Новый") != st or o.get("tgStatusSent") == st:
        return
    if st == "Оплачено" and o.get("paidVia") == "telegram":
        return  # об оплате через бота клиент уже получил сообщение «Покупка завершена»
    chat = client_chat(o.get("clientId"), oid)
    if not chat:
        return
    ref.update({"tgStatusSent": st})
    say(chat, NOTIFY_STATUS[st].format(n=oid[-5:].upper()))


# ---------- напоминания о платежах рассрочки ----------
def reminder_kind(days):
    """days — сколько дней до срока платежа (отрицательное — просрочка)."""
    if days > 3:
        return None
    if days > 0:
        return "pre"
    if days == 0:
        return "due"
    if days >= -2:
        return "late1"
    return "late3"


def _remind_one(ref, oid, o, today):
    sched = o.get("installmentSchedule") or []
    paid = int(o.get("installmentPaid") or 0)
    if not sched or paid >= len(sched) or o.get("status") == "Отменён":
        return
    x = sched[paid]
    days = (date.fromisoformat(x["due"]) - today).days
    kind = reminder_kind(days)
    if not kind:
        return
    key = "p%d_%s" % (x["n"], kind)
    if (o.get("reminders") or {}).get(key):
        return
    n, amount, due = oid[-5:].upper(), money(x["amount"]), fmt_date(x["due"])
    head = "Заказ №%s · платёж %d из %d\nСумма: %s\nСрок: %s" % (n, x["n"], len(sched), amount, due)
    pay = ("Оплатить можно на карту %s (%s) или через Алиф моби / DC City: %s.\n"
           "После оплаты напишите об этом в чат KORVON.SHOP BANK в приложении.") % (CARD, CARD_BANK_NAME, PHONE)
    if kind == "pre":
        txt = "⏰ Скоро платёж по рассрочке (через %d дн.)\n%s\n\n%s" % (days, head, pay)
    elif kind == "due":
        txt = "📅 Сегодня срок платежа по рассрочке\n%s\n\n%s" % (head, pay)
    elif kind == "late1":
        txt = "⚠️ Платёж по рассрочке просрочен\n%s\n\nПожалуйста, оплатите как можно скорее.\n%s" % (head, pay)
    else:
        txt = "⚠️ Платёж по рассрочке просрочен более 2 дней\n%s\n\nПожалуйста, срочно оплатите или напишите нам в чат KORVON.SHOP BANK.\n%s" % (head, pay)
    ref.update({"reminders.%s" % key: True})  # отмечаем до отправки, чтобы не продублировать
    cid = o.get("clientId")
    chat = client_chat(cid, oid)
    if chat:
        say(chat, esc(txt))
    try:
        bank_post(cid, txt)
    except Exception:
        log.exception("bank_post reminder")
    if kind in ("due", "late3"):
        atxt = ("💳 <b>Платёж по рассрочке%s</b>\nЗаказ <code>%s</code> · платёж %d из %d\nКлиент: %s %s\nСумма: %s · срок: %s") % (
            " — просрочка" if kind == "late3" else "", esc(oid), x["n"], len(sched), esc(o.get("clientName")), esc(o.get("clientPhone")), esc(amount), esc(due))
        markup = {"inline_keyboard": [[{"text": "✅ Платёж получен", "callback_data": "ip:%s:%d" % (oid, x["n"])}]]}
        for a in kyc_admins():
            say(a, atxt, reply_markup=markup)


def installment_reminders(now):
    today = now.date()
    for d in db.collection("orders").where("installmentProvider", "in", PROVIDERS).where("creditStatus", "==", "approved").stream():
        try:
            _remind_one(d.reference, d.id, d.to_dict() or {}, today)
        except Exception:
            log.exception("reminder %s", d.id)
            report_exc("напоминание о платеже")


def installment_paid(cb, rest):
    """Админ нажал «Платёж получен»: callback_data = ip:<orderId>:<номер платежа>."""
    oid, _, num = rest.rpartition(":")
    try:
        n = int(num)
    except ValueError:
        return tg("answerCallbackQuery", callback_query_id=cb["id"])
    ref = db.collection("orders").document(oid)
    o = ref.get().to_dict() or {}
    sched = o.get("installmentSchedule") or []
    paid = int(o.get("installmentPaid") or 0)
    if n > len(sched) or paid != n - 1:
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Уже отмечено", show_alert=True)
    done = n >= len(sched)
    upd = {"installmentPaid": n}
    if done:
        upd["creditStatus"] = "closed"
    ref.update(upd)
    short = oid[-5:].upper()
    if done:
        msg = "🎉 Рассрочка по заказу №%s полностью погашена. Спасибо, что вы с KORVON.SHOP!" % short
    else:
        nx = sched[n]
        msg = "✅ Платёж %d из %d по заказу №%s получен. Спасибо!\nСледующий платёж: %s — %s" % (n, len(sched), short, fmt_date(nx["due"]), money(nx["amount"]))
    cid = o.get("clientId")
    chat = client_chat(cid, oid)
    if chat:
        say(chat, esc(msg))
    try:
        bank_post(cid, msg)
    except Exception:
        log.exception("bank_post paid")
    tg("editMessageReplyMarkup", chat_id=cb["message"]["chat"]["id"], message_id=cb["message"]["message_id"],
       reply_markup={"inline_keyboard": [[{"text": "✅ Платёж %d получен" % n, "callback_data": "done"}]]})
    tg("answerCallbackQuery", callback_query_id=cb["id"], text="Готово")


# ---------- напоминание о незавершённой верификации ----------
STEP_NAMES = {"fio": "ФИО", "dob": "дата рождения", "work": "место работы", "phone1": "первый доп. телефон", "phone2": "второй доп. телефон",
              "pass_front": "паспорт (лицевая сторона)", "pass_back": "паспорт (обратная сторона)", "selfie": "аутентификация (селфи)"}


def kyc_abandon_reminders():
    now = int(time.time() * 1000)
    for d in db.collection("kycSessions").stream():
        sess = d.to_dict() or {}
        step = sess.get("step")
        if step not in KYC_ORDER:
            continue
        up = sess.get("updatedAt")
        if not up:
            d.reference.update({"updatedAt": now, "remind": 0})  # старые сессии: отсчёт начинаем с сегодня
            continue
        chat = int(d.id)
        hours = (now - up) / 3600000.0
        done = int(sess.get("remind") or 0)
        if hours >= 168:
            d.reference.delete()
            say(chat, "Верификация отменена: прошло 7 дней без ответа. Начать заново можно кнопкой в чате KORVON.SHOP BANK в приложении.")
        elif hours >= 24 and done < 2:
            d.reference.update({"remind": 2})
            say(chat, "⏰ Вы так и не завершили верификацию KORVON.SHOP BANK (шаг %d из %d). Ваши ответы сохранены — продолжим с того же места. Отмена: /cancel" % (KYC_ORDER.index(step) + 1, len(KYC_ORDER)))
            kyc_ask(chat, step)
        elif hours >= 1 and done < 1:
            d.reference.update({"remind": 1})
            say(chat, "⏰ Вы не закончили верификацию KORVON.SHOP BANK (шаг %d из %d). Ваши ответы сохранены — продолжим с того же места. Отмена: /cancel" % (KYC_ORDER.index(step) + 1, len(KYC_ORDER)))
            kyc_ask(chat, step)


# ---------- подписки Firestore и планировщик ----------
_watchers = {}


def start_watchers():
    for w in list(_watchers.values()):
        try:
            w.unsubscribe()
        except Exception:
            pass
    _watchers.clear()
    _watchers["credit_orders"] = db.collection("orders").where("installmentProvider", "in", PROVIDERS).on_snapshot(on_orders)
    _watchers["all_orders"] = db.collection("orders").on_snapshot(on_all_orders)
    if AI_KEY:
        _watchers["chats"] = db.collection("chats").where("sellerId", "==", BANK).on_snapshot(on_chats)


def check_watchers():
    for name, w in list(_watchers.items()):
        if getattr(w, "is_active", True) is False:
            notify_admins("Подписка на Firestore «%s» остановилась — перезапускаю." % name, key="watch:" + name)
            start_watchers()
            return


def scheduler():
    time.sleep(60)
    while True:
        try:
            check_watchers()
            now = datetime.now(TZ)
            if 9 <= now.hour < 21:  # ночью клиентам не пишем
                kyc_abandon_reminders()
                installment_reminders(now)
                channel_reminders()
        except Exception:
            log.exception("scheduler")
            report_exc("планировщик напоминаний")
        time.sleep(1800)


# ---------- подписка на канал: проверка и напоминания каждые 4 часа ----------
# --- обязательные подписки: каналы / группы / боты. Список хранится в Firestore settings/botSubs,
# --- админ управляет им прямо в боте командой /subs (добавить / удалить).
SUB_ICON = {"channel": "📢", "group": "👥", "bot": "🤖"}
SUB_SESS = {}            # chat_id админа -> {"step": "ref" | "invite_id", "pending": {...}}
_subs_cache = {"t": 0, "v": None}


def default_subs():
    return [{"id": "main", "kind": "channel", "chat": "@" + CHANNEL, "title": "@" + CHANNEL, "url": CHANNEL_URL, "check": True}]


def get_subs(force=False):
    if not force and _subs_cache["v"] is not None and time.time() - _subs_cache["t"] < 60:
        return _subs_cache["v"]
    try:
        d = db.collection("settings").document("botSubs").get()
        v = (d.to_dict() or {}).get("items") if d.exists else None
        if v is None:
            v = default_subs()
    except Exception:
        log.exception("get_subs")
        return _subs_cache["v"] if _subs_cache["v"] is not None else default_subs()
    _subs_cache.update(t=time.time(), v=v)
    return v


def save_subs(items):
    db.collection("settings").document("botSubs").set({"items": items, "updatedAt": int(time.time() * 1000)})
    _subs_cache.update(t=time.time(), v=items)


def sub_btn_text(s):
    return "%s %s%s" % (SUB_ICON.get(s.get("kind"), "📢"), "Запустить " if s.get("kind") == "bot" else "Подписаться: ", s.get("title", ""))[:60]


def subscribe_markup(items=None):
    rows = [[{"text": sub_btn_text(s), "url": s["url"]}] for s in (items if items is not None else get_subs()) if s.get("url")]
    rows.append([{"text": "✅ Я подписался", "callback_data": "subchk"}])
    return {"inline_keyboard": rows}


def member_ok(chat, user_id):
    """True/False — состоит ли пользователь в чате; None — проверить не удалось (бот не админ и т.п.)."""
    r = tg("getChatMember", chat_id=chat, user_id=user_id)
    if r is None:
        return None
    st = r.get("status")
    return st in ("creator", "administrator", "member") or (st == "restricted" and bool(r.get("is_member")))


def subs_check(user_id):
    """(состояние, не подписан на, не удалось проверить). Состояние: True — всё выполнено, False — есть неподписанные, None — проверка не удалась.
    Боты и закрытые ссылки без ID проверить нельзя — они только показываются кнопкой."""
    if wa is not None and wa.is_wa(user_id):
        return True, [], []     # членство в Telegram-каналах у клиента WhatsApp проверить нельзя
    missing, failed = [], []
    for s in get_subs():
        if not s.get("check") or not s.get("chat"):
            continue
        ok = member_ok(s["chat"], user_id)
        if ok is None:
            failed.append(s)
        elif not ok:
            missing.append(s)
    if missing:
        return False, missing, failed
    if failed:
        return None, [], failed
    return True, [], []


def warn_cant_check(failed):
    notify_admins("Бот не может проверить подписку: %s\n<code>%s</code>\nСделайте бота администратором канала (для группы достаточно добавить участником)." % (
        esc(", ".join(f.get("title", "?") for f in failed)), esc(LAST_TG_ERR["text"])), key="chanperm", every=21600)


def on_subcheck(cb):
    uid = cb["from"]["id"]
    state, missing, failed = subs_check(uid)
    if state is None:
        warn_cant_check(failed)
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text="Не удалось проверить подписку. Попробуйте чуть позже.", show_alert=True)
    if state is False:
        names = ", ".join(m.get("title", "?") for m in missing)
        return tg("answerCallbackQuery", callback_query_id=cb["id"], text=("Вы ещё не подписаны: %s. Нажмите кнопку подписки, затем снова «Я подписался»." % names)[:190], show_alert=True)
    now = int(time.time() * 1000)
    try:
        for d in db.collection("users").where("telegramChatId", "==", uid).limit(3).stream():
            d.reference.update({"chSub": True, "chCheckedAt": now})
    except Exception:
        log.exception("subcheck users")
    tg("editMessageText", chat_id=cb["message"]["chat"]["id"], message_id=cb["message"]["message_id"], text="✅ Спасибо! Вы подписаны.")
    tg("answerCallbackQuery", callback_query_id=cb["id"], text="Спасибо за подписку!")


# ---------- управление списком подписок админом внутри бота ----------
def subs_text():
    items = get_subs()
    if not items:
        return "<b>Обязательные подписки</b>\n\nСписок пуст — клиентам ничего не предлагается. Нажмите «Добавить»."
    out = ["<b>Обязательные подписки</b>", "Клиентам приходит предложение подписаться, пока они не подпишутся на всё из списка.", ""]
    for i, s in enumerate(items, 1):
        out.append("%d. %s %s — %s%s" % (i, SUB_ICON.get(s.get("kind"), "📢"), esc(s.get("title", "")), esc(s.get("url", "")),
                                         "" if s.get("check") else "  <i>(без проверки)</i>"))
    return "\n".join(out)


def subs_markup():
    rows = [[{"text": "➕ Добавить канал / группу / бота", "callback_data": "sa"}]]
    for s in get_subs():
        rows.append([{"text": "🗑 Удалить: " + (s.get("title") or "?")[:35], "callback_data": "sd:" + s["id"]}])
    return {"inline_keyboard": rows}


def subs_show(chat, msg_id=None):
    if msg_id:
        return tg("editMessageText", chat_id=chat, message_id=msg_id, text=subs_text(), parse_mode="HTML", disable_web_page_preview=True, reply_markup=subs_markup())
    return say(chat, subs_text(), reply_markup=subs_markup())


ADD_HELP = ("➕ <b>Новая подписка</b>\n\nПришлите одно из:\n"
            "• <code>@username</code> или ссылку <code>t.me/username</code> — публичный канал, группа или бот;\n"
            "• ссылку-приглашение <code>t.me/+…</code> — закрытый канал/группа;\n"
            "• любой пост, <b>пересланный</b> из канала/группы — так бот возьмёт ID и сможет проверять подписку.\n\n"
            "Чтобы бот проверял подписку, он должен быть <b>администратором</b> канала (в группе достаточно участника). "
            "У ботов подписку проверить нельзя — клиенту просто покажется кнопка «Запустить».")
CANCEL_KB = {"inline_keyboard": [[{"text": "✖ Отмена", "callback_data": "sx"}]]}


def sub_finish(chat, item):
    items = get_subs()
    for s in items:
        if s["id"] == item["id"] or (item.get("chat") and s.get("chat") == item["chat"]) or s.get("url") == item.get("url"):
            SUB_SESS.pop(chat, None)
            return say(chat, "Это уже есть в списке.", reply_markup=subs_markup())
    if item["kind"] != "bot" and item.get("chat"):
        item["check"] = member_ok(item["chat"], chat) is not None  # проверка возможна, если бот видит участников
    else:
        item["check"] = False
    save_subs(items + [item])
    SUB_SESS.pop(chat, None)
    note = ""
    if item["kind"] == "bot":
        note = "\n\nПодписку на бота проверить нельзя — клиент увидит кнопку «Запустить»."
    elif not item["check"]:
        note = ("\n\n⚠️ Бот не видит участников этого чата, поэтому подписку проверять не будет (только кнопка). "
                "Сделайте бота администратором, затем удалите и добавьте заново.")
    say(chat, "✅ Добавлено: %s %s%s" % (SUB_ICON.get(item["kind"], "📢"), esc(item["title"]), note))
    subs_show(chat)


def sub_item_from_chat(info, url=None):
    kind = "channel" if info.get("type") == "channel" else "group"
    un = info.get("username")
    return {"id": "s%d" % int(time.time() * 1000), "kind": kind, "chat": ("@" + un) if un else info["id"],
            "title": info.get("title") or ("@" + un if un else "Чат"), "url": ("https://t.me/" + un) if un else url}


def sub_add_input(chat, m, text):
    sess = SUB_SESS.get(chat) or {}
    pend = sess.get("pending") or {}
    # пересланный пост из канала/группы → берём ID и название
    fc = (m.get("forward_origin") or {}).get("chat") or m.get("forward_from_chat")
    if fc and fc.get("id"):
        info = tg("getChat", chat_id=fc["id"]) or fc
        url = pend.get("url") or (("https://t.me/" + info["username"]) if info.get("username") else None) or tg("exportChatInviteLink", chat_id=fc["id"])
        if not url:
            return say(chat, "Не получил ссылку на этот чат. Пришлите ссылку-приглашение <code>t.me/+…</code> или сделайте бота администратором и перешлите пост снова.", reply_markup=CANCEL_KB)
        return sub_finish(chat, sub_item_from_chat(info, url))
    t = (text or "").strip()
    if not t:
        return say(chat, "Пришлите @username, ссылку или перешлите пост из канала.", reply_markup=CANCEL_KB)
    if re.fullmatch(r"-100\d{5,}", t):
        info = tg("getChat", chat_id=int(t))
        if not info:
            return say(chat, "Бот не видит этот чат: <code>%s</code>\nДобавьте бота в чат и повторите." % esc(LAST_TG_ERR["text"]), reply_markup=CANCEL_KB)
        url = pend.get("url") or (("https://t.me/" + info["username"]) if info.get("username") else None) or tg("exportChatInviteLink", chat_id=int(t))
        if not url:
            return say(chat, "Не получил ссылку. Пришлите ссылку-приглашение <code>t.me/+…</code>.", reply_markup=CANCEL_KB)
        return sub_finish(chat, sub_item_from_chat(info, url))
    mi = re.match(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(\+[\w-]+|joinchat/[\w-]+)/?$", t, re.I)
    if mi:
        link = "https://t.me/" + mi.group(1)
        SUB_SESS[chat] = {"step": "invite_id", "pending": {"url": link}}
        return say(chat, "🔒 Закрытая ссылка принята.\nЧтобы бот мог проверять подписку, <b>перешлите сюда любой пост</b> из этого канала/группы (бот должен быть там админом) или пришлите ID чата <code>-100…</code>.\n"
                         "Либо нажмите «Пропустить» — кнопка будет без проверки.",
                   reply_markup={"inline_keyboard": [[{"text": "⏭ Пропустить", "callback_data": "sk"}], [{"text": "✖ Отмена", "callback_data": "sx"}]]})
    mu = re.match(r"^(?:https?://)?(?:www\.)?(?:(?:t|telegram)\.me/)?@?([A-Za-z][\w]{3,31})/?$", t, re.I)
    if not mu:
        return say(chat, "Не понял. Пришлите @username, ссылку t.me/… или перешлите пост из канала.", reply_markup=CANCEL_KB)
    name = mu.group(1)
    info = tg("getChat", chat_id="@" + name)
    if info and info.get("type") in ("channel", "supergroup", "group"):
        return sub_finish(chat, sub_item_from_chat(info))
    if name.lower().endswith("bot"):
        return sub_finish(chat, {"id": "s%d" % int(time.time() * 1000), "kind": "bot", "chat": None, "title": "@" + name, "url": "https://t.me/" + name})
    return say(chat, "Не нашёл «@%s». Проверьте имя. Если канал закрытый — пришлите ссылку-приглашение или перешлите оттуда пост." % esc(name), reply_markup=CANCEL_KB)


def subs_callback(cb, act, arg):
    chat = cb["message"]["chat"]["id"]
    mid = cb["message"]["message_id"]
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    if act == "sm":
        SUB_SESS.pop(chat, None)
        return subs_show(chat, mid)
    if act == "sa":
        SUB_SESS[chat] = {"step": "ref", "pending": {}}
        return tg("editMessageText", chat_id=chat, message_id=mid, text=ADD_HELP, parse_mode="HTML", disable_web_page_preview=True, reply_markup=CANCEL_KB)
    if act == "sx":
        SUB_SESS.pop(chat, None)
        return subs_show(chat, mid)
    if act == "sk":  # закрытая ссылка без проверки
        sess = SUB_SESS.pop(chat, None) or {}
        url = (sess.get("pending") or {}).get("url")
        if not url:
            return subs_show(chat, mid)
        return sub_finish(chat, {"id": "s%d" % int(time.time() * 1000), "kind": "channel", "chat": None, "title": "Закрытый канал/группа", "url": url})
    if act == "sd":
        s = next((x for x in get_subs() if x["id"] == arg), None)
        if not s:
            return subs_show(chat, mid)
        return tg("editMessageText", chat_id=chat, message_id=mid, parse_mode="HTML",
                  text="Удалить из обязательных подписок:\n%s <b>%s</b>?" % (SUB_ICON.get(s.get("kind"), "📢"), esc(s.get("title", ""))),
                  reply_markup={"inline_keyboard": [[{"text": "🗑 Да, удалить", "callback_data": "sdy:" + arg}, {"text": "↩ Назад", "callback_data": "sm"}]]})
    if act == "sdy":
        save_subs([x for x in get_subs() if x["id"] != arg])
        return subs_show(chat, mid)


def channel_reminders():
    """Каждые ~4 часа проверяем клиентов с включёнными уведомлениями; не подписанным шлём сообщение с кнопками подписки."""
    if not any(x.get("check") and x.get("chat") for x in get_subs()):
        return  # проверять нечего (список пуст или одни боты/закрытые ссылки)
    now = int(time.time() * 1000)
    for d in db.collection("users").where("telegramNotifyEnabled", "==", True).stream():
        u = d.to_dict() or {}
        chat = u.get("telegramChatId")
        if not chat or u.get("role") in ("admin", "seller"):
            continue
        gap = 24 * 3600000 if u.get("chSub") else 4 * 3600000 - 60000  # подписанных перепроверяем раз в сутки
        if now - int(u.get("chCheckedAt") or 0) < gap:
            continue
        state, missing, failed = subs_check(chat)
        if state is None:
            warn_cant_check(failed)
            return
        d.reference.update({"chSub": state, "chCheckedAt": now})
        if state is False:
            shown = missing + [x for x in get_subs() if not (x.get("check") and x.get("chat"))]
            say(chat, "📢 Вы ещё не подписаны: %s — там все новинки и акции первыми. Подпишитесь, чтобы ничего не пропустить!" % esc(", ".join(m.get("title", "?") for m in missing)),
                reply_markup=subscribe_markup(shown))
        time.sleep(0.05)


# ═══════════════ РАССЫЛКА О НОВЫХ ТОВАРАХ: ИИ пишет текст под конкретный товар ═══════════════
PROMO_GAP = int(os.environ.get("PROMO_GAP_MIN", "20")) * 60      # пауза между рассылками о разных товарах
PROMO_DAILY_MAX = int(os.environ.get("PROMO_DAILY_MAX", "5"))    # не больше стольких рассылок о товарах в день (защита от спама)

PROMO_SYSTEM = """Ты — копирайтер интернет-магазина электроники KORVON.SHOP (Таджикистан). Напиши короткое сообщение для Telegram о том, что в каталоге появился новый товар.
Требования:
— 1–2 коротких предложения, не больше 200 символов;
— живой, привлекательный тон, подходящий именно этому типу товара: для смартфона — «Новый смартфон уже в каталоге…», для наушников — про звук, для клавиатуры и мыши — про удобство, для ноутбука — про работу и учёбу и т.п.;
— 1–2 уместных эмодзи в тексте;
— называй товар по названию (длинное название можно сократить до бренда и модели);
— опирайся ТОЛЬКО на переданные данные: не выдумывай характеристики, скидки, акции, гарантию, сроки, «хит продаж» и «ограниченную партию»;
— цену не указывай (её добавят отдельно);
— без хэштегов, без markdown и HTML, без кавычек вокруг текста, не начинай с «Привет»;
— пиши по-русски.
Ответ — только сам текст сообщения."""

PROMO_FALLBACK = [
    "🆕 Новинка в каталоге: {name}.",
    "✨ В KORVON.SHOP появился новый товар: {name}.",
    "🛍 Свежее поступление — {name}. Загляните в каталог!",
    "🔥 Встречайте новинку: {name} уже в каталоге.",
    "📦 В каталог добавили {name}. Посмотрите, пока интересно!",
]


def name_of(coll, doc_id):
    """Название каталога/подкаталога (они лежат в GitHub-каталоге, не в Firestore)."""
    try:
        import catalog_sync
        return catalog_sync.name_of(coll, str(doc_id or ""))
    except Exception:
        return ""


def clean_promo(t):
    t = re.sub(r"<[^>]+>", "", t or "")
    t = re.sub(r"\s+", " ", t).strip().strip('"«»“”').strip()
    if len(t) > 260:
        cut = max(t.rfind(x, 0, 260) for x in ".!?…")
        t = t[:cut + 1] if cut > 80 else t[:257].rstrip() + "…"
    return t if len(t) >= 10 else None


def ai_promo_text(p, cat, sub):
    """Текст рассылки под товар от ИИ; None, если ИИ недоступен."""
    if not AI_KEY:
        return None
    chars = "; ".join("%s: %s" % (c.get("key"), c.get("value")) for c in (p.get("characteristics") or [])[:6] if isinstance(c, dict) and c.get("key"))
    info = "Название: %s\nКатегория: %s\nБренд: %s\nХарактеристики: %s\nОписание: %s\nМетка: %s" % (
        p.get("name"), " / ".join(x for x in (cat, sub) if x) or "—", p.get("brand") or "—", chars or "—",
        (p.get("desc") or "—")[:300], p.get("promoLabel") or "—")
    try:
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=40,
                          headers={"x-api-key": AI_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": AI_MODEL, "max_tokens": 200, "temperature": 0.9, "system": PROMO_SYSTEM,
                                "messages": [{"role": "user", "content": info}]})
        j = r.json()
        if r.status_code != 200:
            log.warning("AI promo error %s %s", r.status_code, j)
            notify_admins("ИИ не смог написать текст рассылки: HTTP %s\n<code>%s</code>\nОтправлен обычный шаблон." % (r.status_code, esc(str(j)[:300])), key="aipromo", every=1800)
            return None
        return "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
    except Exception:
        log.exception("ai_promo_text")
        return None


def make_hook(p):
    """(текст, 'ai' | 'fallback')"""
    hook = clean_promo(ai_promo_text(p, name_of("catalogs", p.get("catalogId")), name_of("subcatalogs", p.get("subcatalogId"))))
    if hook:
        return hook, "ai"
    return random.choice(PROMO_FALLBACK).format(name=p.get("name") or "товар"), "fallback"


def promo_rates():
    st = {}
    try:
        st = db.collection("settings").document("main").get().to_dict() or {}
    except Exception:
        log.exception("promo_rates")
    site = (os.environ.get("SITE_URL", "") or st.get("siteUrl") or "").strip()
    if site and not site.lower().startswith("http"):
        site = "https://" + site
    return {"rub": float(st.get("rateRUB") or 8.23), "uzs": float(st.get("rateUZS") or 1304), "site": site}


def fmt_price(n, cc, rates):
    """Цена в валюте клиента, как в приложении: TJS — основная, +7 → RUB, +998 → UZS."""
    n = float(n or 0)
    nb = "\u00a0"
    if cc == "+7":
        return "{:,}".format(round(n * rates["rub"])).replace(",", nb) + " ₽"
    if cc == "+998":
        return "{:,}".format(round(n * rates["uzs"])).replace(",", nb) + " UZS"
    return "{:,.2f}".format(n).replace(",", nb).replace(".", ",") + " TJS"


def promo_message(hook, p, cc, rates):
    line = "💰 <b>%s</b>" % esc(fmt_price(p.get("price"), cc, rates))
    try:
        if p.get("oldPrice") and float(p["oldPrice"]) > float(p.get("price") or 0):
            line += "  <s>%s</s>" % esc(fmt_price(p["oldPrice"], cc, rates))
    except Exception:
        pass
    return esc(hook) + "\n\n" + line


def promo_markup(pid, rates):
    row = [{"text": "📢 Смотреть в Telegram", "url": CHANNEL_URL}]
    if rates.get("site"):
        base = rates["site"]
        row.append({"text": "🌐 Смотреть на сайте", "url": "%s%sproduct=%s" % (base, "&" if "?" in base else "?", pid)})
    return {"inline_keyboard": [row]}


def promo_photo(p):
    """Первое фото товара: data:-картинка из Firestore (декодируем) или ссылка."""
    img = (p.get("images") or [None])[0]
    try:
        if isinstance(img, str) and img.startswith("data:") and "," in img:
            return {"bytes": base64.b64decode(img.split(",", 1)[1])}
        if isinstance(img, str) and img.startswith("http"):
            return {"fid": img}
        if isinstance(img, str) and img.startswith("catalog/img/"):  # фото лежит в GitHub (товар создан ботом / импортирован)
            import catalog_sync
            raw = catalog_sync.read_repo_file(img)
            if raw:
                return {"bytes": raw}
    except Exception:
        log.exception("promo_photo")
    return {}


def send_promo_to(chat, text, markup, photo):
    """Фото с подписью (первый раз загружаем, дальше по file_id) или просто текст. Возвращает результат Telegram либо None."""
    if wa is not None and wa.is_wa(chat):
        return wa.send_promo(chat, text, markup, photo)
    if photo.get("fid") or photo.get("bytes"):
        if photo.get("fid"):
            r = tg("sendPhoto", chat_id=chat, photo=photo["fid"], caption=text[:1024], parse_mode="HTML", reply_markup=markup)
        else:
            r = send_bytes_photo(chat, photo["bytes"], text[:1024], markup)
        if r:
            try:
                photo.clear()
                photo["fid"] = r["photo"][-1]["file_id"]
            except Exception:
                pass
            return r
        if re.search(r"blocked|chat not found|deactivated|kicked", LAST_TG_ERR["text"], re.I):
            return None
        photo.clear()  # фото не принято Telegram — дальше шлём только текст
    return say(chat, text, reply_markup=markup)


def promo_audience():
    seen, out = set(), []
    for d in db.collection("users").where("telegramNotifyEnabled", "==", True).select(["telegramChatId", "countryCode"]).stream():
        u = d.to_dict() or {}
        ch = u.get("telegramChatId")
        if ch and str(ch) not in seen:
            seen.add(str(ch))
            out.append((ch, u.get("countryCode")))
    return out


@firestore.transactional
def _claim_promo_tx(tx, ref):
    if ref.get(transaction=tx).exists:
        return False
    tx.set(ref, {"state": "sending", "at": int(time.time() * 1000)})
    return True


def process_new_product(pid, p):
    """Рассылка о новом товаре всем клиентам с включёнными уведомлениями. Возвращает True, если разослали."""
    log_ref = db.collection("promoLog").document(pid)  # отдельная коллекция, чтобы не трогать документ товара (он тяжёлый, с фото)
    if not _claim_promo_tx(db.transaction(), log_ref):
        return False
    try:
        if p.get("inStock") is False or float(p.get("price") or 0) <= 0 or not p.get("name"):
            log_ref.update({"state": "skipped"})
            return False
        hook, how = make_hook(p)
        rates = promo_rates()
        markup, photo = promo_markup(pid, rates), promo_photo(p)
        sent = failed = 0
        for chat, cc in promo_audience():
            if send_promo_to(chat, promo_message(hook, p, cc, rates), markup, photo):
                sent += 1
            else:
                failed += 1
            time.sleep(0.05)  # ~20 сообщений в секунду — в пределах лимитов Telegram
        log_ref.update({"state": "sent", "sent": sent, "failed": failed, "text": hook, "by": how})
        notify_admins("Рассылка о товаре «%s»: доставлено %d, не доставлено %d.\nТекст (%s): %s" % (
            esc(p.get("name")), sent, failed, "ИИ" if how == "ai" else "шаблон", esc(hook)), key=None, every=0, icon="📣")
        return True
    except Exception:
        log_ref.update({"state": "error"})
        raise


PROMO_Q = []   # id новых товаров (созданных через бота), ждущих рассылки; дублируется в Firestore promoQueue (без чтений, пока очередь пуста)


def promo_enqueue(pid):
    if pid in PROMO_Q:
        return
    PROMO_Q.append(pid)
    try:
        db.collection("promoQueue").document(pid).set({"at": int(time.time() * 1000)})
    except Exception:
        log.exception("promo_enqueue")


def promo_load_queue():
    try:
        for d in db.collection("promoQueue").order_by("at").stream():
            if d.id not in PROMO_Q:
                PROMO_Q.append(d.id)
    except Exception:
        log.exception("promo_load_queue")


def promo_tick():
    """Раз в пару минут: берём самый старый товар из очереди и рассылаем (днём, не чаще раза в PROMO_GAP, не больше PROMO_DAILY_MAX в день)."""
    if not PROMO_Q or not 9 <= datetime.now(TZ).hour < 21:
        return
    import catalog_sync
    st_ref = db.collection("settings").document("botPromo")
    st = st_ref.get().to_dict() or {}
    now_ms = int(time.time() * 1000)
    if now_ms - int(st.get("lastSentAt") or 0) < PROMO_GAP * 1000:
        return
    day = datetime.now(TZ).strftime("%Y-%m-%d")
    count = int(st.get("count") or 0) if st.get("day") == day else 0
    if count >= PROMO_DAILY_MAX:
        return  # товар остаётся в очереди до завтра
    pid = PROMO_Q[0]
    ok = False
    try:
        p = catalog_sync.get_product(pid)
        if p:
            ok = process_new_product(pid, p)
    finally:
        PROMO_Q.pop(0)
        try:
            db.collection("promoQueue").document(pid).delete()
        except Exception:
            pass
        if ok:
            st_ref.set({"lastSentAt": int(time.time() * 1000), "day": day, "count": count + 1}, merge=True)


def promo_loop():
    time.sleep(90)
    promo_load_queue()
    while True:
        try:
            promo_tick()
        except Exception:
            log.exception("promo")
            report_exc("рассылка о новых товарах")
        time.sleep(120)


def promo_preview(chat, arg):
    import catalog_sync
    if arg:
        p = catalog_sync.get_product(arg)
        if not p:
            return say(chat, "Товар с таким id не найден.")
        pid = arg
    else:
        items = catalog_sync.search_products("")
        if not items:
            return say(chat, "Товаров пока нет.")
        p = items[0]
        pid = p["id"]
    hook, how = make_hook(p)
    rates = promo_rates()
    send_promo_to(chat, promo_message(hook, p, "+992", rates), promo_markup(pid, rates), promo_photo(p))
    say(chat, "👆 Так клиенты увидят рассылку о товаре «%s». Текст: %s." % (
        esc(p.get("name")), "написал ИИ" if how == "ai" else "обычный шаблон (ИИ недоступен — проверьте ANTHROPIC_API_KEY)")
        + ("" if rates.get("site") else "\n⚠️ Кнопки «Смотреть на сайте» нет: не задан SITE_URL (переменные на BotHost)."))


# ---------- команды клиента ----------
CREDIT_HUMAN = {"kyc_required": "нужно пройти верификацию", "review": "заявка на проверке (около 2–3 часов)", "rejected": "заявка отклонена",
                "limit_exceeded": "сумма превышает кредитный лимит", "closed": "рассрочка погашена ✅"}
HELP_TEXT = ("Команды:\n/status — на каком шаге заявка и когда ближайший платёж\n/continue — продолжить верификацию с того же места\n"
             "/cancel — отменить верификацию или оплату\n/help — эта подсказка")


def client_ids_for_chat(chat):
    ids = set()
    try:
        for d in db.collection("users").where("telegramChatId", "==", chat).limit(3).stream():
            ids.add(d.id)
        for d in db.collection("kycApplications").where("chatId", "==", chat).limit(5).stream():
            c = (d.to_dict() or {}).get("clientId")
            if c:
                ids.add(c)
    except Exception:
        log.exception("client_ids_for_chat")
    return ids


def status_text(chat):
    out = []
    ks = db.collection("kycSessions").document(str(chat)).get()
    if ks.exists:
        st = (ks.to_dict() or {}).get("step")
        if st in KYC_ORDER:
            out.append("🏦 <b>Верификация</b>: шаг %d из %d — %s.\nПродолжить: /continue · Отменить: /cancel" % (KYC_ORDER.index(st) + 1, len(KYC_ORDER), esc(STEP_NAMES.get(st, st))))
    lines = []
    for cid in client_ids_for_chat(chat):
        try:
            for d in db.collection("orders").where("clientId", "==", cid).where("installmentProvider", "in", PROVIDERS).limit(5).stream():
                o = d.to_dict() or {}
                cs = o.get("creditStatus")
                if not cs:
                    continue
                if cs == "approved":
                    sched, paid = o.get("installmentSchedule") or [], int(o.get("installmentPaid") or 0)
                    if sched and paid < len(sched):
                        x = sched[paid]
                        h = "рассрочка одобрена. Следующий платёж %d из %d: %s — %s" % (x["n"], len(sched), fmt_date(x["due"]), money(x["amount"]))
                    else:
                        h = "рассрочка одобрена"
                else:
                    h = CREDIT_HUMAN.get(cs, cs)
                lines.append("• Заказ №%s: %s" % (d.id[-5:].upper(), h))
        except Exception:
            log.exception("status orders")
    if lines:
        out.append("💳 <b>Рассрочка KORVON.SHOP кредит</b>\n" + esc("\n".join(lines)))
    pay = db.collection("botChats").document(str(chat)).get().to_dict() or {}
    if pay.get("orderId"):
        out.append("🧾 Ждём чек об оплате заказа №%s. Отправьте сюда фото чека. Отмена: /cancel" % esc(str(pay["orderId"])[-5:].upper()))
    return "\n\n".join(out) or "Активных заявок и платежей нет.\nЧтобы оформить заказ, откройте приложение KORVON.SHOP."


def on_command(chat, cmd, text=""):
    if bot_tools and bot_tools.command(chat, cmd, text):
        return
    if price_lists and price_lists.command(chat, cmd, text):
        return
    if cmd in ("/subs", "/channels"):
        if chat not in admin_ids():
            return say(chat, "Только для администратора.")
        SUB_SESS.pop(chat, None)
        return subs_show(chat)
    if cmd == "/catalog":
        if chat not in admin_ids():
            return say(chat, "Только для администратора.")
        arg = (text.split()[1].lower() if len(text.split()) > 1 else "")

        def _catalog_job():
            try:
                import catalog_sync
                if arg in ("sync", "full"):
                    say(chat, "⏳ Запускаю публикацию каталога%s… Напишу, когда закончу." % (" (с пересборкой всех фото)" if arg == "full" else ""))
                    return catalog_sync.request_sync(chat, full=(arg == "full"))
                say(chat, "⏳ Проверяю каталог, GitHub, сайт…")
                say(chat, catalog_sync.report(db) + ("\n\n" + shop_api.report() if shop_api else ""))
            except Exception as e:
                say(chat, "Ошибка проверки: <code>%s</code>" % esc(str(e)[:300]))
        threading.Thread(target=_catalog_job, name="catalog-check", daemon=True).start()
        return
    if cmd == "/promo":
        parts = text.split()
        return promo_preview(chat, parts[1] if len(parts) > 1 else "")
    if cmd == "/status":
        return say(chat, status_text(chat))
    if cmd == "/help":
        return say(chat, HELP_TEXT + ("\n/subs — обязательные подписки: каналы, группы, боты (для админа)\n/catalog — проверка каталога (работает ли публикация на сайт), /catalog sync — опубликовать сейчас (для админа)\n/price — прайс-листы: загрузка и удаление (для админа)\n/menu — меню: новая публикация товара, список товаров, каталоги, импорт резервной копии (админ и продавцы)" if chat in admin_ids() else "\nНапишите название товара, например DDR5 16GB — подскажу цену из прайс-листов."))
    kref = db.collection("kycSessions").document(str(chat))
    if cmd == "/continue":
        ks = kref.get()
        st = (ks.to_dict() or {}).get("step") if ks.exists else None
        if st not in KYC_ORDER:
            return say(chat, "Сейчас нет незавершённой верификации. Узнать статус: /status")
        kref.update({"updatedAt": int(time.time() * 1000), "remind": 0})
        say(chat, "▶️ Продолжаем верификацию — шаг %d из %d." % (KYC_ORDER.index(st) + 1, len(KYC_ORDER)))
        return kyc_ask(chat, st)
    if cmd == "/cancel":
        if bot_tools and bot_tools.cancel(chat):
            return say(chat, "Создание отменено.")
        if kref.get().exists:
            kref.delete()
            return say(chat, "Верификация отменена. Вы можете начать заново кнопкой в чате KORVON.SHOP BANK.")
        bref = db.collection("botChats").document(str(chat))
        if bref.get().exists:
            bref.delete()
            return say(chat, "Оплата отменена. Чтобы вернуться к ней, нажмите «Оплатить» у заказа в приложении.")
        return say(chat, "Сейчас нечего отменять.")
    return say(chat, "Неизвестная команда. Список команд: /help")


# ───────────── цикл ─────────────
def handle(u):
    if "callback_query" in u:
        return on_callback(u["callback_query"])
    m = u.get("message")
    if not m or m["chat"]["type"] != "private":
        return
    chat = m["chat"]["id"]
    text = (m.get("text") or "").strip()
    if text == "/cancel":   # отмена оформления кредита или переписки с клиентом
        hit = False
        for coll in ("creditSessions", "creditRelay"):
            r = db.collection(coll).document(str(chat))
            if r.get().exists:
                r.delete()
                hit = True
        if hit:
            return say(chat, "Оформление кредита / переписка отменены.")
    if not text.startswith("/"):
        cs = db.collection("creditSessions").document(str(chat)).get()
        if cs.exists:
            return credit_message(m, cs.to_dict() or {})
        rl = db.collection("creditRelay").document(str(chat)).get()
        if rl.exists and credit_relay_send(chat, m, rl.to_dict() or {}):
            return
    if chat in SUB_SESS:  # админ в режиме «добавить подписку»
        if text.startswith("/"):
            SUB_SESS.pop(chat, None)
        else:
            return sub_add_input(chat, m, text)
    if text.startswith("/start"):
        arg = text[6:].strip()
        if not arg and bot_tools and bot_tools.role(chat)[0]:
            return bot_tools.show_menu(chat)
        return on_start(chat, m.get("from") or {}, arg)
    if text.startswith("/") and not text.startswith("//"):  # «//» — комментарий в начале firebaseConfig, это не команда
        return on_command(chat, text.split()[0].split("@")[0].lower(), text)
    if shop_api and shop_api.on_message(chat, m):
        return
    if bot_tools and bot_tools.active(chat) and bot_tools.on_message(chat, m):
        return
    if price_lists:   # админ прислал прайс-лист (PDF/Excel/CSV/Word/TXT или фото с подписью «прайс»)
        if m.get("document") and price_lists.on_document(chat, m):
            return
        if m.get("photo") and price_lists.on_photo(chat, m):
            return
    if bot_tools and m.get("document") and bot_tools.on_document(chat, m):
        return
    ks = db.collection("kycSessions").document(str(chat)).get()
    if ks.exists and ks.to_dict().get("step") in KYC_ORDER:
        return kyc_message(m, ks.to_dict())
    if text and price_lists and price_lists.on_text(chat, text, m.get("from")):   # «DDR5 16GB» → название и цена из прайс-листов
        return
    if m.get("photo") or m.get("document"):
        return on_receipt(m)
    if text:
        say(chat, "Для оплаты нажмите «Оплатить» у заказа в приложении. Если вы уже оплатили, отправьте чек фото или файлом.")


bot_tools = None
shop_api = None
price_lists = None


def main():
    global bot_tools, shop_api, price_lists
    tg("deleteWebhook")
    try:  # админ-инструменты: импорт копии, создание каталогов/товаров (bot_tools.py)
        import bot_tools as _bt
        _bt.init(db, tg, say, esc, admin_ids, TOKEN, notify_admins,
                 hooks={"promo_enqueue": promo_enqueue, "watchers": notify_watchers, "send_photo": send_bytes_photo,
                      "channel_post": lambda pid: shop_api and shop_api.announce(pid),
                      "edited": lambda: getattr(_EDIT, "used", False), "inplace": lambda: bool(getattr(_EDIT, "mid", None))})
        bot_tools = _bt
    except Exception:
        log.exception("bot_tools не загружен")
    try:  # прайс-листы: админ присылает файл, клиенты ищут цену по названию (price_lists.py)
        import price_lists as _pl
        _pl.init(db, tg, say, esc, admin_ids, TOKEN, notify_admins)
        price_lists = _pl
    except Exception:
        log.exception("price_lists не загружен")
    try:  # клиенты и заказы магазина без Firebase: SQLite + резерв в приватный GitHub (shop_api.py)
        import shop_api as _sa
        _sa.init(tg, say, esc, admin_ids, TOKEN, notify_admins, db=db, bot_username=lambda: BOT_USERNAME)
        shop_api = _sa
    except Exception:
        log.exception("shop_api не загружен")
        try:   # чтобы причина была видна в Telegram, а не только в логах хостинга
            _tb = traceback.format_exc().strip().splitlines()
            notify_admins("⚠️ Магазин (SQLite) не запустился, заказы не принимаются:\n<code>%s</code>" % esc("\n".join(_tb[-6:])[-900:]),
                          key="shop_api_fail", every=0, icon="⚠️")
        except Exception:
            pass
    if wa is not None:
        try:
            wa.init(real_tg=tg_real, bot_token=TOKEN, handle=handle,
                    site_url=lambda: (shop_api._site_url() if shop_api else (os.environ.get("SITE_URL", "").strip().rstrip("/"))),
                    public_url=lambda: PUBLIC_URL, notify=notify_admins)
        except Exception:
            log.exception("WhatsApp не запущен")
    start_background()
    log.info("Бот запущен. Админы: %s", admin_ids())
    notify_admins("Бот запущен. Если вы его не обновляли — значит он перезапустился после сбоя (причину ищите в логах на BotHost).", key="start", every=0, icon="🔄")
    offset = None
    fails = 0
    while True:
        body = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            body["offset"] = offset
        try:
            res = S.post(API + "getUpdates", json=body, timeout=45).json()
        except Exception as e:
            log.warning("getUpdates: %s", e)
            fails += 1
            if fails == 6:
                notify_admins("Бот не может получить сообщения из Telegram: <code>%s</code>" % esc(str(e)[:300]), key="poll", every=1800)
            time.sleep(3)
            continue
        if not res.get("ok"):
            log.warning("getUpdates: %s", res.get("description"))
            fails += 1
            desc = str(res.get("description"))
            if "Conflict" in desc:
                notify_admins("Бот запущен в двух местах одновременно (Telegram: Conflict). Оставьте только один запуск, иначе сообщения будут теряться.", key="conflict", every=3600)
            elif fails == 6:
                notify_admins("Telegram вернул ошибку при получении сообщений: <code>%s</code>" % esc(desc[:300]), key="poll", every=1800)
            time.sleep(5)
            continue
        fails = 0
        for u in res["result"]:
            offset = u["update_id"] + 1
            try:
                if wa is not None:
                    wa.remember_tg_update(u)
                handle(u)
            except Exception:
                log.exception("Ошибка обработки апдейта")
                report_exc("обработка сообщения клиента")


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:
        if not isinstance(e, (KeyboardInterrupt, SystemExit)):
            log.exception("Бот остановился из-за ошибки")
            report_exc("бот остановился")
        raise
