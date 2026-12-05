# -*- coding: utf-8 -*-
"""
wa_channel.py — WhatsApp (Cloud API от Meta) для бота KORVON.SHOP.

Идея: весь код бота (bot.py, bot_tools.py, shop_api.py) продолжает «говорить на языке Telegram».
Этот модуль стоит между ним и мессенджерами:
  • исходящие вызовы tg("sendMessage" / "sendPhoto" / ...) для клиентов WhatsApp переводятся в WhatsApp Cloud API;
    для клиентов Telegram всё уходит в Telegram как раньше (по chat_id понятно, чей это чат);
  • входящие сообщения WhatsApp (webhook POST /wa) превращаются в «апдейты Telegram» и попадают в тот же handle(u),
    поэтому ВСЕ функции бота (меню админа/продавца, товары, каталоги, заказы, оплата и чеки, кредит и верификация,
    рассылки, напоминания, статус, поддержка) работают в WhatsApp без переписывания;
  • мини-апп (index.html) открывается ссылкой из WhatsApp с одноразовым входом: ?wa=<билет> → /api/wa-auth → токен.

ID клиента WhatsApp = WA_OFFSET + номер телефона (цифры). Так он не пересекается с ID Telegram и безопасно
помещается в JSON/JavaScript (< 2^53) и в SQLite.

Переменные окружения:
  WA_TOKEN            постоянный токен доступа (System User в Meta Business) — ОБЯЗАТЕЛЬНО
  WA_PHONE_ID         ID номера телефона в WhatsApp Cloud API (Phone number ID) — ОБЯЗАТЕЛЬНО
  WA_VERIFY_TOKEN     любая строка; её же указываете в Meta при настройке webhook — ОБЯЗАТЕЛЬНО
  WA_APP_SECRET       «App Secret» приложения Meta (для проверки подписи webhook) — ОБЯЗАТЕЛЬНО
  WA_ADMINS           номера админов WhatsApp через запятую, только цифры: 992901234567,992987654321
  WA_API_VERSION      версия Graph API (по умолчанию v21.0)
  WA_NOTIFY_TEMPLATE  имя одобренного шаблона с одной переменной {{1}} — для уведомлений вне 24-часового окна
  WA_NOTIFY_LANG      язык шаблона (по умолчанию ru)
"""
import base64, collections, hashlib, hmac, html, json, logging, os, re, threading, time, traceback, urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests

log = logging.getLogger("wa")
HERE = os.path.dirname(os.path.abspath(__file__))

WA_OFFSET = 5_000_000_000_000_000
TICKET_TTL = 12 * 3600

_C = {}                                   # настройки и зависимости от бота
_S = requests.Session()
_L = threading.RLock()
_SEEN = collections.OrderedDict()         # id входящих сообщений (WhatsApp присылает повторы)
_MSGMEDIA = collections.OrderedDict()     # (chat, message_id) -> фото/файл, нужно для copyMessage между мессенджерами
_FILEMETA = collections.OrderedDict()     # file_id -> (имя файла, mime)
_CBCHAT = collections.OrderedDict()       # id нажатия кнопки -> чат
_MORE = collections.OrderedDict()         # ключ -> оставшиеся кнопки длинного меню
_LOCKS = {}
_PROF = {}                                # chat -> {"name", "phone"}
_MID = [0]
LAST_ERR = {"text": ""}


def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


def _cap(d, n):
    while len(d) > n:
        d.popitem(last=False)


# ───────────────────────── идентификаторы ─────────────────────────
def is_wa(chat):
    try:
        return int(chat) >= WA_OFFSET
    except Exception:
        return False


def to_chat(phone):
    return WA_OFFSET + int(re.sub(r"\D", "", str(phone)))


def to_phone(chat):
    return str(int(chat) - WA_OFFSET)


def admin_chats():
    out = []
    for x in re.split(r"[,;\n]+", _env("WA_ADMINS")):    # номер можно с пробелами и +
        d = re.sub(r"\D", "", x or "")
        if len(d) >= 8:
            out.append(to_chat(d))
    return out


def enabled():
    return bool(_C.get("ready"))


def _next_mid():
    with _L:
        if not _MID[0]:
            _MID[0] = int(time.time()) % 2_000_000_000
        _MID[0] += 1
        return _MID[0]


# ───────────────────────── профили (имя из WhatsApp) ─────────────────────────
def _prof_path():
    d = _env("DATA_DIR") or os.path.join(HERE, "data")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, "wa_profiles.json")


def _prof_load():
    try:
        with open(_prof_path(), encoding="utf-8") as f:
            _PROF.update({int(k): v for k, v in json.load(f).items()})
    except Exception:
        pass


def _prof_note(chat, name, phone):
    with _L:
        cur = _PROF.get(chat) or {}
        if cur.get("name") == name and cur.get("phone") == phone:
            return
        _PROF[chat] = {"name": name or cur.get("name") or "", "phone": phone}
        try:
            with open(_prof_path(), "w", encoding="utf-8") as f:
                json.dump({str(k): v for k, v in _PROF.items()}, f, ensure_ascii=False)
        except Exception as e:
            log.warning("wa_profiles: %s", e)


def pseudo_user(chat):
    """То, что для Telegram-клиента даёт initData: имя и телефон из WhatsApp (для кнопки «Привязать»)."""
    p = _PROF.get(int(chat)) or {}
    phone = p.get("phone") or to_phone(chat)
    return {"id": int(chat), "first_name": p.get("name") or ("+" + phone), "last_name": "", "username": "",
            "photo_url": "", "phone": "+" + phone, "wa": True}


# ───────────────────────── билеты входа в мини-апп ─────────────────────────
def _secret():
    return hashlib.sha256(b"wa-ticket:" + str(_C.get("bot_token", "")).encode()).digest()


def make_ticket(chat):
    p = _PROF.get(int(chat)) or {}
    pay = base64.urlsafe_b64encode(json.dumps({"c": int(chat), "e": int(time.time()) + TICKET_TTL, "n": p.get("name", "")},
                                              ensure_ascii=False).encode()).decode().rstrip("=")
    return pay + "." + hmac.new(_secret(), pay.encode(), hashlib.sha256).hexdigest()[:32]


def ticket_chat(ticket):
    """ID чата по билету или None (подпись и срок проверяются)."""
    try:
        pay, sig = str(ticket).split(".")
        if not hmac.compare_digest(sig, hmac.new(_secret(), pay.encode(), hashlib.sha256).hexdigest()[:32]):
            return None
        d = json.loads(base64.urlsafe_b64decode(pay + "=" * (-len(pay) % 4)))
        return int(d["c"]) if int(d["e"]) > time.time() and is_wa(d["c"]) else None
    except Exception:
        return None


def api_auth(body, make_token):
    """POST /api/wa-auth {ticket} → токен мини-аппа (тот же Bearer-токен, что у входа по логину)."""
    chat = ticket_chat((body or {}).get("ticket"))
    if not chat:
        return 401, {"ok": False, "error": "Ссылка устарела. Вернитесь в WhatsApp и нажмите кнопку ещё раз."}
    u = pseudo_user(chat)
    return 200, {"ok": True, "token": make_token(chat), "wa": {"id": chat, "name": u["first_name"], "phone": u["phone"]}}


def _link(url, chat):
    """Ссылки на мини-апп и страницу селфи получают билет входа; остальные (канал, сайт) не меняются."""
    url = str(url or "")
    for key in ("site_url", "public_url"):
        try:
            base = (_C[key]() or "").rstrip("/")
        except Exception:
            base = ""
        if base and url.startswith(base):
            return url + ("&" if "?" in url else "?") + "wa=" + make_ticket(chat)
    return url


# ───────────────────────── Cloud API: низкий уровень ─────────────────────────
def _base():
    return "https://graph.facebook.com/%s/" % _env("WA_API_VERSION", "v21.0")


def _hdr():
    return {"Authorization": "Bearer " + _env("WA_TOKEN")}


def _post_msg(chat, payload, tpl_text=None):
    """Отправка сообщения. Возвращает id сообщения WhatsApp или None."""
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to_phone(chat)}
    body.update(payload)
    for attempt in range(2):
        try:
            r = _S.post(_base() + _env("WA_PHONE_ID") + "/messages", headers=_hdr(), json=body, timeout=40)
            j = r.json()
        except Exception as e:
            LAST_ERR["text"] = str(e)
            log.warning("wa send: %s", e)
            return None
        if r.status_code == 200 and j.get("messages"):
            return j["messages"][0].get("id") or "ok"
        err = j.get("error") or {}
        code = err.get("code")
        LAST_ERR["text"] = "%s %s" % (code, err.get("message"))
        if code in (130429, 131056) and attempt == 0:      # слишком часто — пауза и повтор
            time.sleep(2)
            continue
        if code == 131047 and tpl_text and _env("WA_NOTIFY_TEMPLATE"):   # прошло 24 часа с последнего сообщения клиента
            return _send_template(chat, tpl_text)
        log.warning("wa send -> %s %s", r.status_code, LAST_ERR["text"])
        return None
    return None


def _send_template(chat, text):
    t = re.sub(r"\s*\n+\s*", " | ", text).replace("\t", " ")
    t = re.sub(r" {4,}", "   ", t)[:900] + " — ответьте на это сообщение, чтобы продолжить."
    body = {"messaging_product": "whatsapp", "to": to_phone(chat), "type": "template",
            "template": {"name": _env("WA_NOTIFY_TEMPLATE"), "language": {"code": _env("WA_NOTIFY_LANG", "ru")},
                         "components": [{"type": "body", "parameters": [{"type": "text", "text": t}]}]}}
    try:
        r = _S.post(_base() + _env("WA_PHONE_ID") + "/messages", headers=_hdr(), json=body, timeout=40)
        j = r.json()
        if r.status_code == 200 and j.get("messages"):
            return j["messages"][0].get("id") or "ok"
        LAST_ERR["text"] = str((j.get("error") or {}).get("message"))
    except Exception as e:
        LAST_ERR["text"] = str(e)
    return None


def _mark_read(wamid):
    try:
        _S.post(_base() + _env("WA_PHONE_ID") + "/messages", headers=_hdr(), timeout=10,
                json={"messaging_product": "whatsapp", "status": "read", "message_id": wamid})
    except Exception:
        pass


def upload_media(data, mime="image/jpeg", filename="file.jpg"):
    try:
        r = _S.post(_base() + _env("WA_PHONE_ID") + "/media", headers=_hdr(), timeout=120,
                    data={"messaging_product": "whatsapp", "type": mime}, files={"file": (filename, data, mime)})
        return r.json().get("id")
    except Exception as e:
        log.warning("wa upload: %s", e)
        return None


def download_media(file_id):
    """Байты файла WhatsApp по file_id вида wa:<media_id>."""
    mid = str(file_id)[3:] if str(file_id).startswith("wa:") else str(file_id)
    try:
        info = _S.get(_base() + mid, headers=_hdr(), timeout=30).json()
        if not info.get("url"):
            return None
        r = _S.get(info["url"], headers=_hdr(), timeout=180)
        return r.content if r.status_code == 200 else None
    except Exception as e:
        log.warning("wa download: %s", e)
        return None


def _tg_bytes(file_id):
    try:
        info = _C["real_tg"]("getFile", file_id=file_id)
        if not info or not info.get("file_path"):
            return None
        r = requests.get("https://api.telegram.org/file/bot%s/%s" % (_C["bot_token"], info["file_path"]), timeout=180)
        return r.content if r.status_code == 200 else None
    except Exception as e:
        log.warning("tg download: %s", e)
        return None


def _is_wa_fid(x):
    return isinstance(x, str) and x.startswith("wa:")


def _guess(src, kind):
    name, mime = _FILEMETA.get(src) or (None, None)
    if kind == "document":
        return name or "file", mime or "application/octet-stream"
    return name or "photo.jpg", mime or "image/jpeg"


def _media_ref(src, kind="photo"):
    """Что подставить в WhatsApp: {"id": ...} или {"link": ...}. Фото из Telegram скачиваем и загружаем в WhatsApp."""
    name, mime = _guess(src, kind)
    if isinstance(src, (bytes, bytearray)):
        mid = upload_media(bytes(src), mime, name)
        return {"id": mid} if mid else None
    s = str(src or "")
    if s.startswith("wa:"):
        return {"id": s[3:]}
    if s.lower().startswith("http"):
        return {"link": s}
    data = _tg_bytes(s)
    if not data:
        return None
    mid = upload_media(data, mime, name)
    return {"id": mid} if mid else None


# ───────────────────────── текст: Telegram HTML → WhatsApp ─────────────────────────
def html_to_wa(t):
    t = str(t if t is not None else "")
    t = re.sub(r"<a\s+[^>]*?href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
               lambda m: m.group(1) if re.sub(r"<[^>]+>", "", m.group(2)).strip() in ("", m.group(1))
               else "%s (%s)" % (m.group(2), m.group(1)), t, flags=re.S | re.I)
    t = re.sub(r"<pre[^>]*>\s*(?:<code[^>]*>)?", "```", t, flags=re.I)
    t = re.sub(r"(?:</code>)?\s*</pre>", "```", t, flags=re.I)
    t = re.sub(r"</?(?:b|strong)>", "*", t, flags=re.I)
    t = re.sub(r"</?(?:i|em)>", "_", t, flags=re.I)
    t = re.sub(r"</?(?:s|strike|del)>", "~", t, flags=re.I)
    t = re.sub(r"</?code>", "`", t, flags=re.I)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = html.unescape(t)
    t = re.sub(r"\*\s*\*", "", t)
    return t.strip()


def _plain(s):
    return html.unescape(re.sub(r"<[^>]+>", "", str(s or ""))).strip()


def _trim(s, n):
    s = _plain(s)
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def _chunks(text, n=3900):
    out = []
    while len(text) > n:
        cut = text.rfind("\n", 0, n)
        cut = cut if cut > n // 2 else n
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text.strip():
        out.append(text)
    return out or ["—"]


def _reply(chat, wamid):
    return {"message_id": _next_mid(), "chat": {"id": chat, "type": "private"}, "wamid": wamid} if wamid else None


# ───────────────────────── кнопки: inline_keyboard → кнопки/список/ссылка ─────────────────────────
def _plan(markup, chat):
    btns = [b for row in ((markup or {}).get("inline_keyboard") or []) for b in row]
    cbs = [b for b in btns if b.get("callback_data")]
    urls = [(_plain(b.get("text")), _link(b.get("url") or (b.get("web_app") or {}).get("url"), chat))
            for b in btns if b.get("url") or b.get("web_app")]
    if not cbs and not urls:
        return "none", cbs, urls
    if not cbs:
        return ("cta" if len(urls) == 1 else "links"), cbs, urls
    if len(cbs) <= 3 and all(len(_plain(b.get("text"))) <= 20 for b in cbs):
        return "buttons", cbs, urls
    return "list", cbs, urls


def _links_text(urls):
    return "\n".join("🔗 %s: %s" % (l, u) for l, u in urls)


def _interactive(chat, body, action, kind, header=None, tpl=None):
    it = {"type": kind, "body": {"text": body[:1024] or "👇"}, "action": action}
    if header:
        it["header"] = {"type": "image", "image": header}
    return _post_msg(chat, {"type": "interactive", "interactive": it}, tpl)


def _send_list(chat, body, cbs, tpl=None):
    page, rest = cbs, []
    if len(cbs) > 10:
        page, rest = cbs[:9], cbs[9:]
    rows = []
    for b in page:
        full = _plain(b.get("text")) or "•"
        row = {"id": str(b["callback_data"])[:200], "title": _trim(full, 24) or "•"}
        if len(full) > 24:
            row["description"] = _trim(full, 72)
        rows.append(row)
    if rest:
        key = "%x" % _next_mid()
        with _L:
            _MORE[key] = rest
            _cap(_MORE, 500)
        rows.append({"id": "wa:more:" + key, "title": "➡️ Ещё"})
    return _interactive(chat, body, {"button": "Выбрать", "sections": [{"title": "Выберите", "rows": rows}]}, "list", tpl=tpl)


def send_text_markup(chat, text, markup=None, header=None):
    """Главная функция: текст + кнопки Telegram → самое подходящее сообщение WhatsApp."""
    body = html_to_wa(text) or "—"
    kind, cbs, urls = _plan(markup, chat)
    last = None
    if kind in ("none", "links"):
        if kind == "links":
            body += "\n\n" + _links_text(urls)
        parts = _chunks(body)
        for i, part in enumerate(parts):
            last = _post_msg(chat, {"type": "text", "text": {"body": part, "preview_url": True}}, body if i == 0 else None)
        return _reply(chat, last)
    if kind != "cta" and urls:
        body += "\n\n" + _links_text(urls)
    if len(body) > 1000:     # у сообщения с кнопками текст ≤ 1024 символов — длинное отправляем отдельно
        if header:
            _post_msg(chat, {"type": "image", "image": header})
        for i, part in enumerate(_chunks(body)):
            last = _post_msg(chat, {"type": "text", "text": {"body": part, "preview_url": True}}, body if i == 0 else None)
        body, header = "Выберите действие 👇", None
    if kind == "cta":
        label, url = urls[0]
        last = _interactive(chat, body, {"name": "cta_url", "parameters": {"display_text": _trim(label, 20) or "Открыть", "url": url}},
                            "cta_url", header, text)
    elif kind == "buttons":
        acts = {"buttons": [{"type": "reply", "reply": {"id": str(b["callback_data"])[:256], "title": _trim(b["text"], 20) or "•"}} for b in cbs]}
        last = _interactive(chat, body, acts, "button", header, text)
    else:
        if header:
            _post_msg(chat, {"type": "image", "image": header})
        last = _send_list(chat, body, cbs, text)
    return _reply(chat, last)


def send_media(chat, src, caption="", markup=None, kind="photo"):
    """Фото/файл. С кнопками: если можно — кнопки прямо под картинкой, иначе картинка и сразу после неё меню."""
    ref = _media_ref(src, kind)
    if not ref:
        return send_text_markup(chat, caption or "📎", markup)
    cap = html_to_wa(caption)
    plan = _plan(markup, chat)[0]
    if kind == "photo" and plan in ("cta", "buttons"):
        r = send_text_markup(chat, cap[:1000] or "👇", markup, header=ref)
        if r and len(cap) > 1000:
            send_text_markup(chat, cap[1000:])
    else:
        node = {"type": "image", "image": dict(ref, caption=cap[:1000])} if kind == "photo" else \
               {"type": "document", "document": dict(ref, caption=cap[:1000], filename=_guess(src, "document")[0])}
        wamid = _post_msg(chat, node)
        if not wamid and "id" in ref and _is_wa_fid(src):          # id чужого входящего файла не принят — перезагружаем
            data = download_media(src)
            if data:
                nm, mm = _guess(src, kind)
                mid = upload_media(data, mm, nm)
                if mid:
                    node[node["type"]]["id"] = mid
                    wamid = _post_msg(chat, node)
        r = _reply(chat, wamid)
        if r and len(cap) > 1000:
            send_text_markup(chat, cap[1000:])
        if r and plan != "none":
            send_text_markup(chat, "Выберите действие 👇", markup)
    if r is not None:
        r["photo"] = [{"file_id": ("wa:" + ref["id"]) if "id" in ref else ref.get("link")}]
    return r


def send_photo_bytes(chat, jpeg, caption, markup=None):
    return send_media(chat, jpeg, caption, markup, "photo")


def send_promo(chat, text, markup, photo):
    """Рассылка о товаре: фото из кэша/байтов с подписью и кнопками либо просто текст. Кэш фото Telegram не трогаем."""
    src = (photo or {}).get("bytes") or (photo or {}).get("fid")
    if src:
        r = send_media(chat, src, text[:1024], markup, "photo")
        if r:
            return r
    return send_text_markup(chat, text, markup)


# ───────────────────────── подмена tg() ─────────────────────────
def _wa_to_tg(method, field, p):
    """Файл из WhatsApp (чек, паспорт) → Telegram-чату (админу): скачиваем и загружаем."""
    data = download_media(p[field])
    if not data:
        return None
    name, _ = _guess(p[field], "document" if field == "document" else "photo")
    d = {k: v for k, v in p.items() if k != field}
    if isinstance(d.get("reply_markup"), (dict, list)):
        d["reply_markup"] = json.dumps(d["reply_markup"], ensure_ascii=False)
    try:
        j = requests.post("https://api.telegram.org/bot%s/%s" % (_C["bot_token"], method), data=d, files={field: (name, data)}, timeout=90).json()
        return j.get("result") if j.get("ok") else None
    except Exception as e:
        log.warning("wa->tg %s: %s", method, e)
        return None


def _group_to_tg(p):
    media, files = [], {}
    for i, m in enumerate(p.get("media") or []):
        m = dict(m)
        if _is_wa_fid(m.get("media")):
            data = download_media(m["media"])
            if not data:
                continue
            files["f%d" % i] = (_guess(m["media"], "photo")[0], data)
            m["media"] = "attach://f%d" % i
        media.append(m)
    if not media:
        return None
    d = {k: v for k, v in p.items() if k != "media"}
    d["media"] = json.dumps(media, ensure_ascii=False)
    try:
        j = requests.post("https://api.telegram.org/bot%s/sendMediaGroup" % _C["bot_token"], data=d, files=files, timeout=120).json()
        return j.get("result") if j.get("ok") else None
    except Exception as e:
        log.warning("wa->tg group: %s", e)
        return None


def tg(method, _t=40, **p):
    real = _C["real_tg"]
    chat = p.get("chat_id")
    to_wa = chat is not None and is_wa(chat)
    try:
        if method in ("sendMessage", "editMessageText") and to_wa:      # у WhatsApp нет правки сообщений — шлём новое
            return send_text_markup(chat, p.get("text", ""), p.get("reply_markup"))
        if method in ("editMessageReplyMarkup", "deleteMessage", "editMessageCaption", "pinChatMessage") and to_wa:
            return True
        if method == "answerCallbackQuery":
            c = _CBCHAT.get(p.get("callback_query_id"))
            if c is not None:
                if p.get("show_alert") and p.get("text"):
                    send_text_markup(c, p["text"])
                return True
        if method in ("sendPhoto", "sendDocument"):
            field = "photo" if method == "sendPhoto" else "document"
            if to_wa:
                return send_media(chat, p.get(field), p.get("caption", ""), p.get("reply_markup"), "photo" if field == "photo" else "document")
            if _is_wa_fid(p.get(field)):
                return _wa_to_tg(method, field, p)
        if method == "sendMediaGroup":
            media = p.get("media") or []
            if to_wa:
                res = []
                for m in media:
                    r = send_media(chat, m.get("media"), m.get("caption", ""), None, "photo")
                    if r:
                        res.append(r)
                return res or None
            if any(_is_wa_fid(m.get("media")) for m in media):
                return _group_to_tg(p)
        if method == "copyMessage":
            src, mid = p.get("from_chat_id"), p.get("message_id")
            if to_wa or (src is not None and is_wa(src)):
                meta = _MSGMEDIA.get((int(src), int(mid)))
                if not meta:
                    return None
                f = "photo" if meta["kind"] == "photo" else "document"
                return tg("sendPhoto" if f == "photo" else "sendDocument", chat_id=chat, caption=meta.get("caption", ""), **{f: meta["fid"]})
        if method == "getFile" and _is_wa_fid(p.get("file_id")):
            return {"file_id": p["file_id"], "file_path": p["file_id"]}
        if method == "getChat" and to_wa:
            return {"id": int(chat), "type": "private", "first_name": pseudo_user(chat)["first_name"]}
        if method == "getChatMember" and p.get("user_id") is not None and is_wa(p["user_id"]):
            return {"status": "member", "user": {"id": int(p["user_id"])}}
        if to_wa:            # прочие методы Telegram для чата WhatsApp бессмысленны
            return None
    except Exception:
        log.exception("wa.tg %s", method)
        return None
    return real(method, _t, **p)


def _remember(chat, mid, kind, fid, caption):
    with _L:
        _MSGMEDIA[(int(chat), int(mid))] = {"kind": kind, "fid": fid, "caption": caption or ""}
        _cap(_MSGMEDIA, 3000)


def remember_tg_update(u):
    """Запоминает фото/файлы клиентов Telegram — чтобы чек можно было переслать админу в WhatsApp."""
    try:
        m = u.get("message") or {}
        if m.get("photo"):
            _remember(m["chat"]["id"], m["message_id"], "photo", m["photo"][-1]["file_id"], m.get("caption"))
        elif m.get("document"):
            _remember(m["chat"]["id"], m["message_id"], "document", m["document"]["file_id"], m.get("caption"))
    except Exception:
        pass


# ───────────────────────── входящие: WhatsApp → «апдейт Telegram» ─────────────────────────
ALIASES = {"меню": "/menu", "menu": "/menu", "статус": "/status", "status": "/status", "отмена": "/cancel", "cancel": "/cancel",
           "помощь": "/help", "help": "/help", "продолжить": "/continue", "continue": "/continue", "старт": "/start", "start": "/start"}


def _alias(text):
    t = text.strip()
    m = re.fullmatch(r"(?i)(?:/?start|старт)\s+(\S+)", t)      # ссылка wa.me/<номер>?text=start%20p_123
    if m:
        return "/start " + m.group(1)
    return ALIASES.get(t.lower(), t)


def _convert(msg, name):
    phone = re.sub(r"\D", "", str(msg.get("from") or ""))
    if len(phone) < 8:
        return None
    chat = to_chat(phone)
    _prof_note(chat, name, phone)
    mid = _next_mid()
    frm = {"id": chat, "is_bot": False, "first_name": name or ("+" + phone), "username": "", "language_code": "ru"}
    base = {"message_id": mid, "chat": {"id": chat, "type": "private"}, "from": frm, "date": int(time.time())}
    t = msg.get("type")
    if t == "text":
        base["text"] = _alias((msg.get("text") or {}).get("body", ""))
        return {"update_id": mid, "message": base}
    if t in ("interactive", "button"):
        if t == "interactive":
            ir = msg.get("interactive") or {}
            data = (ir.get("button_reply") or ir.get("list_reply") or {}).get("id")
        else:
            data = (msg.get("button") or {}).get("payload") or (msg.get("button") or {}).get("text")
        if not data:
            return None
        if str(data).startswith("wa:more:"):
            with _L:
                rest = _MORE.pop(str(data)[8:], None)
            if rest:
                _send_list(chat, "Ещё варианты 👇", rest)
            else:
                send_text_markup(chat, "Список устарел. Напишите «меню».")
            return None
        with _L:
            _CBCHAT[msg["id"]] = chat
            _cap(_CBCHAT, 3000)
        return {"update_id": mid, "callback_query": {"id": msg["id"], "from": frm, "data": str(data),
                                                      "message": {"message_id": mid, "chat": base["chat"]}}}
    if t == "image":
        im = msg.get("image") or {}
        fid = "wa:" + im.get("id", "")
        _FILEMETA[fid] = ("photo.jpg", im.get("mime_type") or "image/jpeg")
        _cap(_FILEMETA, 3000)
        base["photo"] = [{"file_id": fid, "file_unique_id": im.get("id", ""), "width": 0, "height": 0}]
        if im.get("caption"):
            base["caption"] = im["caption"]
        _remember(chat, mid, "photo", fid, im.get("caption"))
        return {"update_id": mid, "message": base}
    if t == "document":
        d = msg.get("document") or {}
        fid = "wa:" + d.get("id", "")
        _FILEMETA[fid] = (d.get("filename") or "file", d.get("mime_type") or "application/octet-stream")
        _cap(_FILEMETA, 3000)
        base["document"] = {"file_id": fid, "file_unique_id": d.get("id", ""), "file_name": d.get("filename") or "file",
                            "mime_type": d.get("mime_type") or "application/octet-stream"}
        if d.get("caption"):
            base["caption"] = d["caption"]
        _remember(chat, mid, "document", fid, d.get("caption"))
        return {"update_id": mid, "message": base}
    send_text_markup(chat, "Этот тип сообщений бот не понимает. Отправьте текст или фото (для чека — фото или файл).")
    return None


def _process(msg, name):
    chat = None
    try:
        _mark_read(msg.get("id"))
        u = _convert(msg, name)
        if not u:
            return
        chat = ((u.get("message") or (u.get("callback_query") or {}).get("message") or {}).get("chat") or {}).get("id")
        with _L:
            lock = _LOCKS.setdefault(chat, threading.Lock())
        with lock:                       # сообщения одного клиента обрабатываются по очереди
            _C["handle"](u)
    except Exception:
        log.exception("wa: ошибка обработки сообщения")
        try:
            tb = traceback.format_exc().strip().splitlines()
            _C["notify"]("<b>Ошибка в боте</b> (WhatsApp):\n<code>%s</code>" % html.escape("\n".join(tb[-3:])[-900:]),
                         key="wa-exc:" + tb[-1][:80])
        except Exception:
            pass


def verify(path):
    """GET /wa?hub.mode=subscribe&hub.verify_token=...&hub.challenge=... — проверка адреса webhook в Meta."""
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(path).query))
    tok = _env("WA_VERIFY_TOKEN")
    if tok and q.get("hub.mode") == "subscribe" and hmac.compare_digest(q.get("hub.verify_token", ""), tok):
        return 200, q.get("hub.challenge", "")
    return 403, "forbidden"


def webhook(raw, signature):
    """POST /wa — входящие сообщения. Подпись X-Hub-Signature-256 обязательна: без неё любой мог бы писать «от имени» админа."""
    if not enabled():
        return
    secret = _env("WA_APP_SECRET")
    if not secret:
        log.error("WA_APP_SECRET не задан — webhook WhatsApp отклонён (нельзя проверить подпись)")
        return
    exp = "sha256=" + hmac.new(secret.encode(), raw or b"", hashlib.sha256).hexdigest()
    if not hmac.compare_digest(exp, signature or ""):
        log.warning("wa webhook: неверная подпись")
        return
    try:
        data = json.loads(raw)
    except Exception:
        return
    for e in data.get("entry") or []:
        for ch in e.get("changes") or []:
            v = ch.get("value") or {}
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name", "") for c in v.get("contacts") or []}
            for m in v.get("messages") or []:
                wid = m.get("id")
                with _L:
                    if wid in _SEEN:
                        continue
                    _SEEN[wid] = 1
                    _cap(_SEEN, 5000)
                _C["pool"].submit(_process, m, names.get(m.get("from"), ""))


def init(real_tg, bot_token, handle, site_url, public_url, notify):
    """Вызывается из bot.main(). Без WA_TOKEN / WA_PHONE_ID WhatsApp выключен, бот работает как раньше."""
    if not (_env("WA_TOKEN") and _env("WA_PHONE_ID")):
        log.info("WhatsApp выключен (нет WA_TOKEN / WA_PHONE_ID)")
        return False
    _C.update(real_tg=real_tg, bot_token=bot_token, handle=handle, site_url=site_url, public_url=public_url, notify=notify,
              pool=ThreadPoolExecutor(max_workers=8), ready=True)
    _prof_load()
    log.info("WhatsApp включён: номер %s, админов WhatsApp: %d", _env("WA_PHONE_ID"), len(admin_chats()))
    if not _env("WA_APP_SECRET") or not _env("WA_VERIFY_TOKEN"):
        log.error("Задайте WA_APP_SECRET и WA_VERIFY_TOKEN — иначе webhook WhatsApp не заработает")
    return True
