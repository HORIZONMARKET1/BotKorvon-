#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Прайс-листы для бота KORVON.SHOP.

Админ присылает боту файл (PDF, Excel .xlsx/.xls, CSV, Word .docx, TXT; фото/скан — через ИИ) —
бот сам находит в нём названия и цены и сохраняет их в Firestore (коллекция priceLists, закрыта правилами для клиентов).
Любой пользователь пишет боту «DDR5 16GB» — бот ищет по всем прайс-листам и отвечает названием и ценой.

Команды: /price (админ: панель прайс-листов; с текстом — поиск), кнопка «💰 Прайс-листы» в /menu.
Наценка: к ценам в USD клиент видит закуп + ступенчатая надбавка (/markup; по умолчанию до 10$: +1, 10–50: +5, 50–100: +10, 100–500: +35, 500–1500: +50, от 1500: +80).
Голос: пользователь с доступом присылает голосовое — бот сам распознаёт речь на сервере (офлайн-движок Vosk, без ключей и внешних сервисов; модель скачивается один раз)
и ищет товар как по тексту. Если заданы GROQ_API_KEY / OPENAI_API_KEY — используется более точный Whisper.
Доступ: админы и пользователи, активировавшие промокод (/promo: код на N человек; пользователь отправляет код боту или открывает ссылку t.me/бот?start=КОД).
Курс: цена в сомони = цена USD × (официальный курс НБТ на сегодня + надбавка к курсу 0.05; /rate). Источник: nbt.tj, запасные — frankfurter (НБТ), open.er-api.
Копия на GitHub: data/prices/<id>.json в ПРИВАТНОМ репозитории SHOP_REPO (токен SHOP_TOKEN или GH_TOKEN, ветка SHOP_BRANCH=main);
если Firestore пуст — прайсы восстанавливаются из GitHub при старте.
Переменные: ANTHROPIC_API_KEY (необязательно: ИИ читает сканы, фото и «трудные» файлы), CURRENCY (валюта по умолчанию, TJS).
Зависимости: pdfplumber, openpyxl, xlrd, python-docx (см. requirements.txt) — импортируются лениво.
"""
import base64, csv, difflib, hashlib, io, json, logging, os, re, shutil, subprocess, threading, time, zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

log = logging.getLogger("price_lists")

C = {}                 # db, tg, say, esc, admin_ids, token, notify
LISTS = {}             # list_id -> {"meta": {...}, "items": [...]}
VOCAB = set()          # слова всех прайсов (для исправления опечаток)
ALLTOK = set()         # все слова прайсов
STT_HINT = [""]        # подсказка распознавателю речи: частые слова прайса
PHON = {}              # «звуковой ключ» → латинские слова прайсов (кенон/канон → canon)
LAST = {}              # chat -> {"res": [...], "i": сколько показано, "q": запрос}
_LOCK = threading.RLock()
_LOADED = {"ok": False, "err": ""}

MAX_PAGES = 400
MAX_ROWS = 300000
CHUNK = 300            # позиций в одном документе Firestore (лимит документа 1 МБ)
SHOW = 6               # сколько результатов показывать за раз
DEFAULT_CUR = (os.environ.get("CURRENCY") or "TJS").strip().upper()
EXT_OK = ("pdf", "xlsx", "xlsm", "xls", "csv", "tsv", "txt", "docx")
EXT_CAPTION = ("json", "zip", "gz", "doc", "ods")   # эти форматы берём, только если в подписи слово «прайс»


def init(db, tg, say, esc, admin_ids, token, notify):
    C.update(db=db, tg=tg, say=say, esc=esc, admin_ids=admin_ids, token=token, notify=notify)
    threading.Thread(target=load_all, name="price-load", daemon=True).start()
    if stt_backend() == "vosk":
        threading.Thread(target=vosk_prepare, name="vosk-prepare", daemon=True).start()


def _say(chat, text, **kw):
    return C["say"](chat, text[:3990], **kw)


def _esc(x):
    return C["esc"](x)


def _is_admin(chat):
    try:
        return chat in set(C["admin_ids"]())
    except Exception:
        return False


def _kb(rows):
    return {"inline_keyboard": rows}


def _btn(text, data):
    return {"text": text, "callback_data": "pr:" + data}


# ═════════════════════════ числа, валюты ═════════════════════════
_CUR = [("USD", r"\$|usd|дол+ар"), ("EUR", r"€|\beur\b|евро"), ("TJS", r"\btjs\b|смн|сомон|\bсом\b|сомони"),
        ("RUB", r"₽|\brub\b|руб"), ("UZS", r"\buzs\b|\bсум\b|сўм"), ("KZT", r"\bkzt\b|тенге|₸"),
        ("UAH", r"\buah\b|грн|₴"), ("CNY", r"\bcny\b|¥|юан")]


def _cur_of(text):
    t = str(text or "").lower()
    for code, rx in _CUR:
        if re.search(rx, t):
            return code
    return None


def _num(v):
    """Ячейка → цена (float > 0) или None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if 0 < v < 1e9 else None
    s = str(v).strip().replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ")
    if not s or len(s) > 30:
        return None
    if not re.fullmatch(r"[^\d\-]{0,5}\d[\d ., ]*[^\d]{0,12}", s):
        return None
    m = re.search(r"\d[\d ., ]*\d|\d", s)
    if not m:
        return None
    n = m.group(0).replace(" ", "")
    if "," in n and "." in n:
        dec = "," if n.rfind(",") > n.rfind(".") else "."
        n = n.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in n:
        n = n.replace(",", ".") if re.search(r",\d{1,2}$", n) and n.count(",") == 1 else n.replace(",", "")
    elif "." in n:
        if n.count(".") > 1 or (re.search(r"\.\d{3}$", n) and re.fullmatch(r"[1-9]\d{0,2}\.\d{3}", n)):
            n = n.replace(".", "")
    try:
        x = float(n)
    except ValueError:
        return None
    return x if 0 < x < 1e9 else None


def _fmt(v):
    if v is None:
        return "—"
    if abs(v - round(v)) < 0.005:
        return "{:,}".format(int(round(v))).replace(",", " ")
    return "{:,.2f}".format(v).replace(",", " ")


def _fmtr(v):
    """Курс: до 4 знаков, минимум 2 (9.3355; 9.35)."""
    t = ("%.4f" % v).rstrip("0")
    return t + "0" * (2 - len(t.split(".")[1])) if "." in t else t


def _txt(v):
    if v is None:
        return ""
    if isinstance(v, float) and v == int(v):
        v = int(v)
    return re.sub(r"\s+", " ", str(v).replace("\u00a0", " ")).strip()


# ═════════════════════════ распознавание таблицы ═════════════════════════
_NAME_H = re.compile(r"наименован|название|товар|номенклатур|модель|описани|продукт|позици|\bname\b|\bitem\b|product|description|model|title|^имя$")
_SKU_H = re.compile(r"артикул|\bкод\b|\bsku\b|part\s*n|\bp/?n\b|\bарт\b|партномер|штрих|barcode|\bid\b")
_QTY_H = re.compile(r"остаток|наличи|кол-?во|количеств|\bqty\b|stock|склад|available|\bшт\b")
_PRICE_H = re.compile(r"цен|price|стоимост|\bcost\b|прайс|\bопт|розн|дилер|dealer|retail|wholesale|\busd\b|\beur\b|\$|€|₽|сомон|смн|\btjs\b|руб|тенге|amount|тариф|\brrp\b|мрц|ррц|\bsale\b")
_EXCL_H = re.compile(r"итог|сумма|\btotal\b|скидк|discount|%|№|\bn\b|курс|rate|ндс|vat|вес|weight|гарант")


def _find_cols(row):
    """Строка-заголовок → {name, sku, qty, prices:[(idx,label,cur)]} или None."""
    name = sku = qty = None
    prices, hits = [], 0
    names = {}
    for i, c in enumerate(row):
        t = _txt(c).lower()
        if not t or len(t) > 60 or _num(c) is not None:
            continue
        names[i] = _txt(c)
        if _EXCL_H.search(t) and not _PRICE_H.search(t):
            continue
        if _QTY_H.search(t) and not _PRICE_H.search(t):
            if qty is None:
                qty = i
            hits += 1
        elif _SKU_H.search(t) and not _PRICE_H.search(t):
            if sku is None:
                sku = i
            hits += 1
        elif _PRICE_H.search(t) and not _EXCL_H.search(t):
            label = re.sub(r"(?i)цена|price|стоимость|cost|usd|eur|tjs|rub|сомони|смн|руб\w*|долл?\w*|[$€₽]", "", _txt(c)).strip(" ,.:;-—()/") or ""
            prices.append((i, label[:24], _cur_of(t)))
            hits += 1
        elif _NAME_H.search(t):
            if name is None:
                name = i
            hits += 1
    if not prices or hits < 2:
        return None
    if name is None and len(row) < 2:
        return None
    return {"name": name, "sku": sku, "qty": qty, "prices": prices, "hdr": names}


def _guess_cols(rows):
    """Заголовка нет — угадываем: название = самый «текстовый» столбец, цена = первый числовой правее него."""
    width = max((len(r) for r in rows), default=0)
    if width < 2:
        return None
    stat = []
    body = [r for r in rows if sum(1 for c in r if _txt(c)) >= 2][:3000]
    if len(body) < 2:
        return None
    for j in range(width):
        vals = [r[j] if j < len(r) else None for r in body]
        txt = [_txt(v) for v in vals if _txt(v)]
        nums = [_num(v) for v in vals]
        nums = [x for x in nums if x]
        words = [t for t in txt if re.search(r"[^\W\d_]{2,}", t) and _num(t) is None]
        stat.append({"words": len(words), "len": sum(len(t) for t in words) / max(1, len(words)), "nums": nums})
    name = max(range(width), key=lambda j: (stat[j]["words"] * min(stat[j]["len"], 60)))
    if stat[name]["words"] < max(2, len(body) * 0.3):
        return None
    cand = []
    for j in range(width):
        if j == name:
            continue
        nums = stat[j]["nums"]
        if len(nums) < max(2, len(body) * 0.5):
            continue
        ints = all(float(x).is_integer() for x in nums)
        seq = ints and sorted(nums)[:5] == list(range(1, 6))        # нумерация строк 1,2,3…
        small = ints and sorted(nums)[len(nums) // 2] <= 50         # количество, а не цена
        cand.append((j, seq, small))
    cand = [c for c in cand if not c[1]]
    good = [c for c in cand if not c[2]] or cand
    right = [c for c in good if c[0] > name] or good
    if not right:
        return None
    j = right[0][0]
    return {"name": name, "sku": None, "qty": None, "prices": [(j, "", None)], "hdr": {}, "guessed": True}


class _Parser:
    """Читает таблицы подряд (листы Excel, таблицы PDF) и копит позиции."""

    def __init__(self, cur=None):
        self.items, self.cols, self.cat, self.skipped, self.first_cols = [], None, "", 0, None
        self.cur = cur or None          # валюта прайса, найденная в шапке/названии файла
        self.sheet = ""

    def _ctx_cur(self, rows):
        if self.cur:
            return
        for r in rows[:15]:
            c = _cur_of(" ".join(_txt(x) for x in r if isinstance(x, str)))
            if c:
                self.cur = c
                return

    def feed(self, rows, sheet=""):
        rows = [list(r) for r in rows if r]
        if not rows:
            return
        self.sheet = sheet
        self._ctx_cur(rows)
        if self.cols is None and not any(_find_cols(r) for r in rows[:80]):
            g = _guess_cols(rows)
            if g:
                self.cols = g
                self.first_cols = self.first_cols or g
        for r in rows:
            if len(self.items) >= MAX_ROWS:
                return
            self._row(r)

    def _row(self, r):
        nonempty = [i for i, v in enumerate(r) if _txt(v)]
        if not nonempty:
            return
        h = _find_cols(r)
        if h:
            self.cols = h
            self.first_cols = self.first_cols or h
            return
        cols = self.cols
        if cols is None:
            return

        def at(i):
            return r[i] if i is not None and i < len(r) else None
        used = {cols["sku"], cols["qty"]} | {p[0] for p in cols["prices"]}
        ni = cols["name"]
        if ni is None:
            ni = next((i for i in range(len(r)) if i not in used and re.search(r"[^\W\d_]{2,}", _txt(at(i))) and _num(at(i)) is None), None)
        name = _txt(at(ni))
        prices = []
        for idx, label, cur in cols["prices"]:
            v = _num(at(idx))
            if v:
                prices.append({"l": label, "v": round(v, 4), "c": cur or self.cur or ""})
        letters = re.search(r"[^\W\d_]{2,}", name)
        if name and letters and prices and not re.match(r"(?i)^(итого|всего|total|сумма|subtotal)\b", name):
            it = {"n": name[:200], "x": prices[:4]}
            sku = _txt(at(cols["sku"]))
            if sku and sku != name:
                it["a"] = sku[:40]
            q = _txt(at(cols["qty"]))
            if q:
                it["q"] = q[:20]
            if self.cat:
                it["g"] = self.cat[:80]
            self.items.append(it)
        elif len(nonempty) == 1 and re.search(r"[^\W\d_]{2,}", _txt(r[nonempty[0]])) and len(_txt(r[nonempty[0]])) < 90:
            self.cat = _txt(r[nonempty[0]])        # строка из одной ячейки — название раздела
        elif name and not prices:
            self.skipped += 1


# ═════════════════════════ текстовые строки (PDF без таблиц, TXT) ═════════════════════════
_TAIL = re.compile(r"""^(?P<name>.*?\S)\s*(?P<sep>[\s|:;…\-–—.]{1,40}?)\s*
                   (?P<cur0>[$€₽])?\s*(?P<num>\d{1,3}(?:[ \u00a0,.]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*
                   (?P<cur1>usd|eur|rub|tjs|uzs|сомони|смн|сом|руб\.?|долл?\.?|₽|\$|€|c)?\.?\s*$""", re.X | re.I)


def _parse_lines(lines, relaxed=False, cur=None):
    p = _Parser(cur)
    cat = ""
    for ln in lines:
        ln = _txt(ln)
        if len(ln) < 4 or not re.search(r"[^\W\d_]{2,}", ln):
            continue
        m = _TAIL.match(ln)
        if m:
            name, sep, cur_hit = m.group("name"), m.group("sep") or "", (m.group("cur0") or m.group("cur1") or "")
            strict = bool(cur_hit) or len(sep) >= 2 or "|" in sep or "…" in sep or re.search(r"[-–—:.]", sep)
            v = _num(m.group("num"))
            if v and (strict or relaxed) and re.search(r"[^\W\d_]{2,}", name) and len(name) >= 3:
                if not re.match(r"(?i)^(итого|всего|total|сумма)\b", name):
                    c = _cur_of(cur_hit) or p.cur or ""
                    it = {"n": name.strip(" .:;|-–—")[:200], "x": [{"l": "", "v": round(v, 4), "c": c}]}
                    if cat:
                        it["g"] = cat[:80]
                    p.items.append(it)
                    continue
        if len(ln) < 70 and not re.search(r"\d{3,}", ln):
            cat = ln
        if not p.cur:
            p.cur = _cur_of(ln)
    return p


# ═════════════════════════ чтение файлов ═════════════════════════
def _decode(raw):
    for enc in ("utf-8-sig", "utf-16", "cp1251", "cp866"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def _read_csv(raw):
    text = _decode(raw)
    head = text[:5000]
    delim = max(";,\t|", key=lambda d: head.count(d))
    return [list(r) for r in csv.reader(io.StringIO(text), delimiter=delim)]


def _read_xlsx(raw):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        if getattr(ws, "sheet_state", "visible") != "visible":
            continue
        try:
            ws.reset_dimensions()
        except Exception:
            pass
        rows = []
        for i, r in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_ROWS:
                break
            rows.append(list(r))
        out.append((ws.title, rows))
    return out


def _read_xls(raw):
    import xlrd
    wb = xlrd.open_workbook(file_contents=raw)
    out = []
    for sh in wb.sheets():
        if sh.visibility != 0:
            continue
        out.append((sh.name, [sh.row_values(i) for i in range(min(sh.nrows, MAX_ROWS))]))
    return out


def _read_docx(raw):
    import docx
    d = docx.Document(io.BytesIO(raw))
    tables = []
    for t in d.tables:
        tables.append([[c.text for c in r.cells] for r in t.rows])
    lines = [p.text for p in d.paragraphs]
    return tables, lines


def _read_pdf(raw):
    tables, lines, pages = [], [], 0
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            pages = len(pdf.pages)
            for page in pdf.pages[:MAX_PAGES]:
                try:
                    for tb in page.extract_tables() or []:
                        tables.append(tb)
                except Exception:
                    pass
                try:
                    lines.extend((page.extract_text() or "").splitlines())
                except Exception:
                    pass
    except ImportError:
        from pypdf import PdfReader
        rd = PdfReader(io.BytesIO(raw))
        pages = len(rd.pages)
        for page in rd.pages[:MAX_PAGES]:
            lines.extend((page.extract_text() or "").splitlines())
    return tables, lines, pages


def _dedupe(items):
    seen, out = set(), []
    for it in items:
        k = (it["n"].lower(), it.get("a", ""), it["x"][0]["v"])
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def _result(items, parser, method, cur):
    items = _dedupe(items)
    cols = (parser.first_cols if parser else None) or {}
    hdr = cols.get("hdr") or {}
    desc = []
    if cols.get("name") is not None and cols["name"] in hdr:
        desc.append("название → «%s»" % hdr[cols["name"]])
    elif cols.get("guessed"):
        desc.append("колонки определены автоматически")
    pr = [hdr.get(i) or ("колонка %d" % (i + 1)) for i, _l, _c in cols.get("prices") or []]
    if pr:
        desc.append("цена → " + ", ".join("«%s»" % x for x in pr))
    return {"items": items, "method": method, "cur": (parser.cur if parser and parser.cur else None) or cur or DEFAULT_CUR,
            "cols": "; ".join(desc), "skipped": parser.skipped if parser else 0}


def parse_file(name, raw, cur_hint=None):
    """(имя файла, байты) → {"items": [...], "method": str, "cur": str, "cols": str, "skipped": int}. Бросает исключение при ошибке чтения."""
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    cur = cur_hint or _cur_of(name)
    if ext in ("xlsx", "xlsm", "xls"):
        sheets = _read_xls(raw) if ext == "xls" else _read_xlsx(raw)
        p = _Parser(cur)
        for title, rows in sheets:
            if not p.cur:
                p.cur = _cur_of(title)
            p.feed(rows, title)
        return _result(p.items, p, "Excel (листов: %d)" % len(sheets), cur)
    if ext in ("csv", "tsv"):
        p = _Parser(cur)
        p.feed(_read_csv(raw))
        return _result(p.items, p, "CSV", cur)
    if ext == "docx":
        tables, lines = _read_docx(raw)
        p = _Parser(cur)
        for t in tables:
            p.feed(t)
        if len(p.items) >= 3:
            return _result(p.items, p, "Word (таблицы)", cur)
        q = _parse_lines(lines, False, cur)
        if len(q.items) < 3:
            q = _parse_lines(lines, True, cur)
        return _result(p.items + q.items, p if p.items else q, "Word (таблицы)" if p.items else "Word (текст)", cur)
    if ext == "pdf":
        tables, lines, pages = _read_pdf(raw)
        p = _Parser(cur)
        for t in tables:
            p.feed(t)
        if len(p.items) >= 3:
            return _result(p.items, p, "PDF (таблицы, страниц: %d)" % pages, cur)
        q = _parse_lines(lines, False, cur)
        if len(q.items) < 3:
            q = _parse_lines(lines, True, cur)
        r = _result(q.items if len(q.items) >= len(p.items) else p.items, q if len(q.items) >= len(p.items) else p, "PDF (текст, страниц: %d)" % pages, cur)
        r["text_lines"] = lines
        r["pages"] = pages
        return r
    if ext in ("txt", "text"):
        lines = _decode(raw).splitlines()
        q = _parse_lines(lines, False, cur)
        if len(q.items) < 3:
            q = _parse_lines(lines, True, cur)
        r = _result(q.items, q, "текст", cur)
        r["text_lines"] = lines
        return r
    raise ValueError("Формат .%s не поддерживается" % ext)


# ═════════════════════════ ИИ (сканы, фото, трудные файлы) ═════════════════════════
AI_SYS = ("Ты извлекаешь позиции из прайс-листа. Верни ТОЛЬКО JSON-массив объектов вида "
          '{"name": "полное название товара", "price": число, "currency": "USD|EUR|TJS|RUB|… или пусто", "sku": "артикул или пусто", "category": "раздел или пусто"}. '
          "Если цен несколько (опт/розница) — бери первую (основную). Пропускай строки без цены, итоги, шапки и рекламу. Ничего не выдумывай и не переводи названия. "
          "Без пояснений и без markdown.")


def ai_enabled():
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def _ai_call(content, max_tokens=8000):
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    r = requests.post("https://api.anthropic.com/v1/messages",
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                      json={"model": os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5").strip(), "max_tokens": max_tokens,
                            "system": AI_SYS, "messages": [{"role": "user", "content": content}]}, timeout=280)
    j = r.json()
    if r.status_code != 200:
        raise RuntimeError("ИИ: HTTP %s %s" % (r.status_code, str(j)[:200]))
    text = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
    out = []
    for m in re.finditer(r"\{[^{}]*\}", text):          # терпимо к обрезанному ответу
        try:
            out.append(json.loads(m.group(0)))
        except Exception:
            pass
    return out


def _ai_items(rows, cur):
    items = []
    for o in rows:
        name, v = _txt(o.get("name")), _num(o.get("price"))
        if not name or not v:
            continue
        it = {"n": name[:200], "x": [{"l": "", "v": round(v, 4), "c": _cur_of(o.get("currency")) or cur or ""}]}
        if _txt(o.get("sku")):
            it["a"] = _txt(o.get("sku"))[:40]
        if _txt(o.get("category")):
            it["g"] = _txt(o.get("category"))[:80]
        items.append(it)
    return items


def ai_parse(name, raw, lines=None, cur=None):
    """ИИ читает файл: текстовые строки — кусками, скан/фото — целиком."""
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    got = []
    if lines and sum(len(x) for x in lines) > 200:
        chunks, buf = [], ""
        for ln in lines:
            if len(buf) + len(ln) > 9000:
                chunks.append(buf)
                buf = ""
            buf += ln + "\n"
        if buf.strip():
            chunks.append(buf)
        with ThreadPoolExecutor(max_workers=3) as ex:
            for rows in ex.map(lambda t: _ai_call([{"type": "text", "text": t}]), chunks[:30]):
                got += rows
    elif ext == "pdf":
        got = _ai_call([{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(raw).decode()}},
                        {"type": "text", "text": "Извлеки все позиции с ценами из этого прайс-листа."}], 16000)
    elif ext in ("jpg", "jpeg", "png", "webp"):
        mt = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[ext]
        got = _ai_call([{"type": "image", "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(raw).decode()}},
                        {"type": "text", "text": "Извлеки все позиции с ценами из этого прайс-листа."}], 16000)
    return _dedupe(_ai_items(got, cur))


# ═════════════════════════ наценка ═════════════════════════
DEFAULT_TIERS = [(0, 1), (10, 5), (50, 10), (100, 35), (500, 50), (1500, 80)]   # (цена от, надбавка в $)
MARKUP = {"on": True, "tiers": list(DEFAULT_TIERS), "cur": "USD"}


def sale_price(v, cur):
    """Цена закупа из прайса → цена для клиента. Ступень «от» включительно (ровно 10$ → ступень 10–50)."""
    if v is None or not MARKUP["on"] or (cur or "").upper() != MARKUP["cur"]:
        return v
    add = 0
    for frm, a in MARKUP["tiers"]:
        if v >= frm:
            add = a
    return round(v + add, 2)


def tiers_text():
    t = MARKUP["tiers"]
    rows = []
    for i, (frm, a) in enumerate(t):
        to = ("до %s" % _fmt(t[i + 1][0])) if i + 1 < len(t) else "и выше"
        rows.append("• от %s %s: <b>+%s$</b>" % (_fmt(frm), to, _fmt(a)))
    return "\n".join(rows)


def _markup_save():
    try:
        C["db"].collection("priceConfig").document("markup").set({"on": MARKUP["on"], "tiers": [{"from": f, "add": a} for f, a in MARKUP["tiers"]]})
    except Exception:
        log.exception("markup save")
    try:
        gh_put_file("data/price-markup.json", json.dumps({"on": MARKUP["on"], "tiers": MARKUP["tiers"]}).encode(), "price: markup")
    except Exception:
        log.exception("markup gh")


def _markup_load():
    try:
        d = C["db"].collection("priceConfig").document("markup").get().to_dict()
        if d and d.get("tiers"):
            MARKUP["on"] = bool(d.get("on", True))
            MARKUP["tiers"] = sorted((float(t["from"]), float(t["add"])) for t in d["tiers"])
    except Exception:
        log.exception("markup load")


def markup_command(chat, text):
    """/markup — показать; /markup 0:1 10:5 50:10 … — задать (цена_от:надбавка); /markup off|on|reset."""
    args = text.split()[1:]
    if not args:
        st = "включена" if MARKUP["on"] else "ВЫКЛЮЧЕНА"
        return _say(chat, "<b>💲 Наценка на прайс-листы</b> — %s\nПрименяется к ценам в USD; клиент видит закуп + надбавка:\n%s\n\n"
                    "Изменить: <code>/markup 0:1 10:5 50:10 100:35 500:50 1500:80</code> (цена от : надбавка)\n"
                    "<code>/markup off</code> — без наценки · <code>/markup on</code> · <code>/markup reset</code> — по умолчанию" % (st, tiers_text()))
    a0 = args[0].lower()
    if a0 in ("off", "on", "reset"):
        if a0 == "reset":
            MARKUP.update(on=True, tiers=list(DEFAULT_TIERS))
        else:
            MARKUP["on"] = a0 == "on"
    else:
        try:
            t = sorted((float(x.split(":")[0].replace(",", ".")), float(x.split(":")[1].replace(",", "."))) for x in args)
            if not t or t[0][0] != 0:
                raise ValueError("первая ступень должна начинаться с 0, например 0:1")
        except Exception as e:
            return _say(chat, "❌ Не понял шкалу: %s\nПример: <code>/markup 0:1 10:5 50:10 100:35 500:50 1500:80</code>" % _esc(e))
        MARKUP.update(on=True, tiers=t)
    LAST.clear()
    _markup_save()
    markup_command(chat, "/markup")


# ═════════════════════════ курс USD → TJS ═════════════════════════
RATE = {"base": None, "date": "", "src": "", "at": 0.0, "manual": None, "margin": 0.05}
_RATE_LOCK = threading.Lock()


def _sane(x):
    try:
        x = float(str(x).replace(",", "."))
    except Exception:
        return None
    return x if 3 < x < 40 else None


def _find_rate(o):
    if isinstance(o, dict):
        for k in ("rate", "TJS", "tjs", "value"):
            if k in o and not isinstance(o[k], (dict, list)) and _sane(o[k]):
                return _sane(o[k])
        for v in o.values():
            r = _find_rate(v)
            if r:
                return r
    elif isinstance(o, list):
        for v in o:
            r = _find_rate(v)
            if r:
                return r
    return None


def _fetch_rate():
    """Официальный курс USD→TJS на сегодня. Возвращает (курс, источник) или бросает исключение."""
    errs = []
    try:    # 1) сайт Национального банка Таджикистана
        h = requests.get("https://www.nbt.tj/en/kurs/", timeout=12, headers={"User-Agent": "Mozilla/5.0"}).text
        t = re.sub(r"<[^>]+>", " ", h)
        m = re.search(r"US\s*Dollar\D{0,60}?(\d{1,2}[.,]\d{2,5})", t, re.I)
        if m and _sane(m.group(1)):
            return _sane(m.group(1)), "НБТ nbt.tj"
        errs.append("nbt: не нашёл USD")
    except Exception as e:
        errs.append("nbt: %s" % str(e)[:60])
    try:    # 2) тот же курс НБТ через frankfurter
        r = requests.get("https://api.frankfurter.dev/v2/rate/USD/TJS", params={"providers": "NBT"}, timeout=12)
        v = _find_rate(r.json()) if r.status_code == 200 else None
        if v:
            return v, "НБТ (frankfurter)"
        errs.append("frankfurter: %s" % r.status_code)
    except Exception as e:
        errs.append("frankfurter: %s" % str(e)[:60])
    try:    # 3) рыночный курс
        r = requests.get("https://open.er-api.com/v6/latest/USD", timeout=12)
        v = _sane((r.json().get("rates") or {}).get("TJS"))
        if v:
            return v, "рыночный (open.er-api)"
        errs.append("er-api: нет TJS")
    except Exception as e:
        errs.append("er-api: %s" % str(e)[:60])
    raise RuntimeError("; ".join(errs))


def _rate_save():
    d = {"manual": RATE["manual"], "margin": RATE["margin"], "base": RATE["base"], "date": RATE["date"], "src": RATE["src"]}
    try:
        C["db"].collection("priceConfig").document("rate").set(d)
    except Exception:
        log.exception("rate save")
    try:
        gh_put_file("data/price-rate.json", json.dumps({"manual": RATE["manual"], "margin": RATE["margin"]}).encode(), "price: rate settings")
    except Exception:
        log.exception("rate gh")


def _rate_load():
    try:
        d = C["db"].collection("priceConfig").document("rate").get().to_dict()
        if d:
            RATE.update(manual=d.get("manual"), margin=float(d.get("margin", 0.05)))
            if d.get("base") and not RATE["base"]:
                RATE.update(base=d["base"], date=d.get("date", ""), src=d.get("src", ""), at=time.time() - 3500)
    except Exception:
        log.exception("rate load")


def rate_info():
    """{'rate': итоговый курс для клиентов, 'base': курс НБТ, 'margin', 'manual', 'date', 'src'} или None, если курса нет."""
    if RATE["manual"]:
        return {"rate": float(RATE["manual"]), "base": None, "margin": 0, "manual": True, "date": "", "src": "задан вручную"}
    if not RATE["base"] or time.time() - RATE["at"] > 3600:
        with _RATE_LOCK:
            if not RATE["base"] or time.time() - RATE["at"] > 3600:
                try:
                    v, src = _fetch_rate()
                    changed = RATE["base"] != v
                    RATE.update(base=v, src=src, date=datetime.now().strftime("%d.%m.%Y"), at=time.time())
                    if changed:
                        threading.Thread(target=_rate_save, daemon=True).start()
                except Exception as e:
                    log.warning("курс не получен: %s", e)
                    RATE["at"] = time.time() - 3300        # повтор через ~5 минут; пока работаем на последнем известном курсе
    if not RATE["base"]:
        return None
    return {"rate": round(RATE["base"] + RATE["margin"], 4), "base": RATE["base"], "margin": RATE["margin"], "manual": False, "date": RATE["date"], "src": RATE["src"]}


def rate_command(chat, text):
    """/rate — курс; админ: /rate 9.35 (зафиксировать), /rate auto (по НБТ), /rate margin 0.05 (надбавка к курсу НБТ)."""
    args = text.split()[1:]
    if args and _is_admin(chat):
        a = args[0].lower()
        try:
            if a == "auto":
                RATE["manual"] = None
            elif a == "margin" and len(args) > 1:
                RATE["margin"] = float(args[1].replace(",", "."))
                RATE["manual"] = None
            elif _sane(a):
                RATE["manual"] = _sane(a)
            else:
                raise ValueError(a)
        except Exception:
            return _say(chat, "❌ Не понял. Примеры: <code>/rate 9.35</code> (зафиксировать), <code>/rate auto</code>, <code>/rate margin 0.05</code>")
        _rate_save()
    ri = rate_info()
    if not ri:
        return _say(chat, "⚠️ Курс USD→TJS сейчас получить не удалось — проверьте позже или задайте вручную: <code>/rate 9.35</code>")
    if ri["manual"]:
        s = "💱 Курс задан вручную: <b>1$ = %s TJS</b>\nВернуть авто-курс НБТ: <code>/rate auto</code>" % _fmtr(ri["rate"])
    else:
        s = "💱 Курс НБТ на %s: 1$ = %s TJS (%s)\nНадбавка к курсу: +%s\nПрименяется: <b>1$ = %s TJS</b>" % (
            _esc(ri["date"]), _fmtr(ri["base"]), _esc(ri["src"]), _fmtr(ri["margin"]), _fmtr(ri["rate"]))
    if _is_admin(chat):
        s += "\n\nИзменить: <code>/rate 9.35</code> · <code>/rate margin 0.05</code> · <code>/rate auto</code>"
    _say(chat, s)


# ═════════════════════════ доступ по промокодам ═════════════════════════
CODES = {}      # КОД -> {"limit": N, "used": n, "active": bool, "users": [id], "at": ms, "by": id}
ACCESS = {}     # str(id) -> {"name": str, "username": str, "code": str, "at": ms}
_ACC_LOCK = threading.RLock()
CODE_RE = re.compile(r"[A-Z0-9_-]{4,24}")
_BOT = {}


def has_access(chat):
    return _is_admin(chat) or str(chat) in ACCESS


def _code_like(q):
    """Похоже на промокод: одно слово из латиницы/цифр/-/_ , обязательно с цифрой или - _ (чтобы не путать с обычными словами)."""
    u = q.strip().upper()
    return bool(CODE_RE.fullmatch(u)) and bool(re.search(r"[0-9_-]", u))


def _bot_link(code):
    try:
        if "u" not in _BOT:
            _BOT["u"] = (C["tg"]("getMe") or {}).get("username") or ""
        if _BOT["u"]:
            return "https://t.me/%s?start=%s" % (_BOT["u"], code)
    except Exception:
        pass
    return ""


def _access_load():
    try:
        db = C["db"]
        codes = {d.id: d.to_dict() for d in db.collection("priceCodes").stream()}
        acc = {d.id: d.to_dict() for d in db.collection("priceAccess").stream()}
        with _ACC_LOCK:
            CODES.clear()
            CODES.update(codes)
            ACCESS.clear()
            ACCESS.update(acc)
    except Exception:
        log.exception("access load")


def _access_save(code=None, uid=None, delete=False):
    """Запись изменений в Firestore и копия всего списка доступа в GitHub (приватный репозиторий)."""
    try:
        db = C["db"]
        if code:
            ref = db.collection("priceCodes").document(code)
            ref.delete() if delete or code not in CODES else ref.set(CODES[code])
        if uid:
            ref = db.collection("priceAccess").document(str(uid))
            ref.delete() if str(uid) not in ACCESS else ref.set(ACCESS[str(uid)])
    except Exception:
        log.exception("access save")
    threading.Thread(target=_access_gh, daemon=True).start()


def _access_gh():
    try:
        with _ACC_LOCK:
            data = json.dumps({"codes": CODES, "access": ACCESS}, ensure_ascii=False).encode("utf-8")
        gh_put_file("data/price-access.json", data, "price: access")
    except Exception:
        log.exception("access gh")


def _display_name(user):
    user = user or {}
    return (user.get("first_name") or "").strip() or ("@" + user["username"] if user.get("username") else "") or "друг"


WELCOME = ("✅ Добро пожаловать, <b>%s</b>!\nПрайс-цены вам доступны.\n"
           "Отправьте имя товара, который вам нужен — например: <code>DDR5 16GB</code>")


def activate(chat, code, user=None):
    """Пробует активировать промокод. None — такого кода нет; True — доступ выдан/уже есть; False — код не сработал (ответ уже отправлен)."""
    code = code.strip().upper()
    with _ACC_LOCK:
        c = CODES.get(code)
        if c is None:
            return None
        name = _display_name(user)
        if has_access(chat):
            _say(chat, "✅ <b>%s</b>, у вас уже есть доступ к прайс-ценам.\nОтправьте имя товара, например: <code>DDR5 16GB</code>" % _esc(name))
            return True
        if not c.get("active", True):
            _say(chat, "❌ Этот промокод отключён. Обратитесь к администратору.")
            return False
        if int(c.get("used", 0)) >= int(c.get("limit", 0)):
            _say(chat, "❌ Лимит активаций этого промокода исчерпан. Обратитесь к администратору за новым промокодом.")
            return False
        c["used"] = int(c.get("used", 0)) + 1
        c.setdefault("users", []).append(str(chat))
        ACCESS[str(chat)] = {"name": name, "username": (user or {}).get("username") or "", "code": code, "at": int(time.time() * 1000)}
        used, limit = c["used"], c["limit"]
    _access_save(code=code, uid=chat)
    _say(chat, WELCOME % _esc(name))
    try:
        C["notify"]("Промокод <code>%s</code> активирован: %s%s (id %s) — %d из %d" % (code, _esc(name), (" @" + user["username"]) if (user or {}).get("username") else "", chat, used, limit),
                    key="promo-%s-%s" % (code, chat), every=0, icon="🎟")
    except Exception:
        pass
    return True


def on_start(chat, user, arg):
    """/start КОД (ссылка t.me/бот?start=КОД) → активация. True — это был промокод."""
    return activate(chat, arg, user) is not None if arg and arg.strip().upper() in CODES else False


def _new_code(limit, custom=None, by=None):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    import random
    rnd = random.SystemRandom()
    code = (custom or "").strip().upper()
    if not code:
        while True:
            code = "PRICE-" + "".join(rnd.choice(alphabet) for _ in range(6))
            if code not in CODES:
                break
    CODES[code] = {"limit": int(limit), "used": 0, "active": True, "users": [], "at": int(time.time() * 1000), "by": str(by or "")}
    _access_save(code=code)
    return code


def _code_msg(code):
    c = CODES[code]
    link = _bot_link(code)
    return ("🎟 Промокод создан: <code>%s</code>\nАктиваций: %d из %d\n\nПользователь отправляет этот код боту%s" %
            (code, c["used"], c["limit"], (" или открывает ссылку:\n" + link) if link else "."))


def promo_panel(chat):
    with _ACC_LOCK:
        rows = sorted(CODES.items(), key=lambda kv: -(kv[1].get("at") or 0))
    lines = []
    for i, (k, c) in enumerate(rows[:20], 1):
        lines.append("%d. <code>%s</code> — %d/%d %s" % (i, k, c.get("used", 0), c.get("limit", 0), "" if c.get("active", True) else "⏸ выкл"))
    txt = "<b>🎟 Промокоды на доступ к прайс-ценам</b>\nПользователей с доступом: <b>%d</b>\n\n%s\n\n" % (len(ACCESS), "\n".join(lines) or "Промокодов пока нет.")
    txt += ("Создать: кнопки ниже или <code>/promo new 10</code> (код на 10 человек), <code>/promo new 5 VIP2026</code> (свой код).\n"
            "<code>/promo users</code> — кто активировал · <code>/promo kick ID</code> — закрыть доступ · <code>/promo limit КОД 20</code> — изменить лимит · "
            "<code>/promo off КОД</code> / <code>on</code> / <code>del</code>")
    kb = [[_btn("➕ на 1", "cn:1"), _btn("➕ на 5", "cn:5"), _btn("➕ на 10", "cn:10"), _btn("➕ на 50", "cn:50")]]
    for k, c in rows[:12]:
        kb.append([_btn(("⏸ " if c.get("active", True) else "▶️ ") + k, "ct:" + k), _btn("🗑 " + k, "cd:" + k)])
    kb.append([_btn("💰 Прайс-листы", "l")])
    _say(chat, txt, reply_markup=_kb(kb))


def promo_command(chat, text, user=None):
    args = text.split()[1:]
    if not _is_admin(chat):          # обычный пользователь: «/promo КОД»
        if args and activate(chat, args[0], user) is None:
            _say(chat, "❌ Промокод не найден. Проверьте код и отправьте ещё раз.")
        elif not args:
            _say(chat, "Отправьте промокод сообщением — и прайс-цены станут вам доступны.")
        return
    if not args:
        return promo_panel(chat)
    a = args[0].lower()
    try:
        if a == "new":
            n = int(args[1]) if len(args) > 1 else 1
            custom = args[2].upper() if len(args) > 2 else ""
            if not 1 <= n <= 100000:
                raise ValueError("число людей от 1 до 100000")
            if custom and (not _code_like(custom) or custom in CODES):
                raise ValueError("свой код: 4–24 символа A–Z, 0–9, - _ (обязательно с цифрой или - _), и он не должен существовать")
            return _say(chat, _code_msg(_new_code(n, custom, chat)))
        if a == "users":
            rows = sorted(ACCESS.items(), key=lambda kv: -(kv[1].get("at") or 0))
            lines = ["%d. %s%s — id <code>%s</code> · %s · %s" % (i, _esc(v.get("name") or "?"), (" @" + _esc(v["username"])) if v.get("username") else "", k, _esc(v.get("code") or ""),
                                                           datetime.fromtimestamp((v.get("at") or 0) / 1000).strftime("%d.%m.%Y")) for i, (k, v) in enumerate(rows[:50], 1)]
            return _say(chat, "<b>👥 Доступ к прайс-ценам: %d</b>\n\n%s" % (len(rows), "\n".join(lines) or "пока никого") + ("\n\n…показаны первые 50" if len(rows) > 50 else ""))
        if a == "kick" and len(args) > 1:
            uid = args[1]
            if uid not in ACCESS:
                return _say(chat, "Пользователь с id %s не найден среди тех, у кого есть доступ." % _esc(uid))
            code = ACCESS.pop(uid).get("code")
            if code in CODES and uid in CODES[code].get("users", []):
                CODES[code]["users"].remove(uid)
                CODES[code]["used"] = max(0, int(CODES[code].get("used", 1)) - 1)
            _access_save(code=code if code in CODES else None, uid=uid)
            return _say(chat, "🚫 Доступ пользователя %s закрыт (место в промокоде %s освобождено)." % (_esc(uid), _esc(code or "")))
        if a in ("off", "on", "del", "limit") and len(args) > 1:
            code = args[1].upper()
            if code not in CODES:
                return _say(chat, "Промокод %s не найден." % _esc(code))
            if a == "del":
                CODES.pop(code)
                _access_save(code=code, delete=True)
                return _say(chat, "🗑 Промокод %s удалён (уже активировавшие сохраняют доступ)." % _esc(code))
            if a == "limit":
                lim = int(args[2])
                if lim < 1:
                    raise ValueError("лимит должен быть больше 0")
                CODES[code]["limit"] = lim
            else:
                CODES[code]["active"] = a == "on"
            _access_save(code=code)
            return promo_panel(chat)
        raise ValueError("неизвестная команда")
    except Exception as e:
        _say(chat, "❌ %s\nПримеры: <code>/promo new 10</code>, <code>/promo new 5 VIP2026</code>, <code>/promo off КОД</code>, <code>/promo limit КОД 20</code>, <code>/promo kick ID</code>" % _esc(e))


# ═════════════════════════ копия на GitHub (приватный SHOP_REPO) ═════════════════════════
_GH = {"private": None, "err": "", "at": 0, "lock": threading.Lock()}


def _gh_cfg():
    repo = os.environ.get("SHOP_REPO", "").strip()
    tok = (os.environ.get("SHOP_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    return repo, tok, (os.environ.get("SHOP_BRANCH") or "main").strip()


def _gh(method, path, **kw):
    repo, tok, _b = _gh_cfg()
    return requests.request(method, "https://api.github.com/repos/%s%s" % (repo, path),
                            headers={"Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json"}, timeout=90, **kw)


def gh_status():
    repo, tok, _b = _gh_cfg()
    if not (repo and tok):
        return "не настроена (нужны SHOP_REPO и SHOP_TOKEN/GH_TOKEN)"
    if _GH["private"] is False:
        return "⚠️ репозиторий %s ПУБЛИЧНЫЙ — копия отключена" % repo
    if _GH["err"]:
        return "ошибка: " + _GH["err"]
    return "✅ %s → data/prices/" % repo


def _gh_ready():
    """Можно ли писать в GitHub: настроен и репозиторий приватный (цены не должны быть публичными)."""
    repo, tok, _b = _gh_cfg()
    if not (repo and tok):
        return False
    if _GH["private"] is None:
        r = requests.get("https://api.github.com/repos/" + repo, headers={"Authorization": "Bearer " + tok}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError("репозиторий %s недоступен для токена (HTTP %s)" % (repo, r.status_code))
        _GH["private"] = bool(r.json().get("private"))
        if not _GH["private"]:
            try:
                C["notify"]("Репозиторий <code>%s</code> ПУБЛИЧНЫЙ — копия прайс-листов на GitHub отключена. Сделайте его Private (Settings → Danger zone → Change visibility)." % repo, key="price-public", every=86400)
            except Exception:
                pass
    return bool(_GH["private"])


def _gh_sha(path):
    g = _gh("GET", "/contents/%s" % path, params={"ref": _gh_cfg()[2]})
    return g.json().get("sha") if g.status_code == 200 else None


def gh_save(lid):
    """Копия прайса в GitHub. Возвращает строку-статус для админа."""
    try:
        if not _gh_ready():
            return "☁️ Копия на GitHub: " + gh_status()
        L = LISTS.get(lid)
        if not L:
            return ""
        data = json.dumps({"meta": L["meta"], "items": [_clean(i) for i in L["items"]]}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        path = "data/prices/%s.json" % lid
        with _GH["lock"]:
            for attempt in (0, 1):
                body = {"message": "price: %s (%d)" % (L["meta"].get("name", lid)[:60], len(L["items"])), "branch": _gh_cfg()[2],
                        "content": base64.b64encode(data).decode()}
                sha = _gh_sha(path)
                if sha:
                    body["sha"] = sha
                r = _gh("PUT", "/contents/%s" % path, json=body)
                if r.status_code in (200, 201):
                    _GH["err"] = ""
                    return "☁️ Копия на GitHub сохранена: <code>%s</code>" % path
                if attempt:
                    raise RuntimeError("GitHub %s: %s" % (r.status_code, r.text[:150]))
    except Exception as e:
        _GH["err"] = str(e)[:150]
        log.exception("gh_save")
        return "⚠️ Копия на GitHub не сохранена: <code>%s</code>" % _esc(str(e)[:150])
    return ""


def gh_put_file(path, data, msg):
    if not _gh_ready():
        return
    with _GH["lock"]:
        for attempt in (0, 1):
            body = {"message": msg, "branch": _gh_cfg()[2], "content": base64.b64encode(data).decode()}
            sha = _gh_sha(path)
            if sha:
                body["sha"] = sha
            if _gh("PUT", "/contents/%s" % path, json=body).status_code in (200, 201):
                return


def gh_delete(lid):
    try:
        if not _gh_ready():
            return
        path = "data/prices/%s.json" % lid
        with _GH["lock"]:
            sha = _gh_sha(path)
            if sha:
                _gh("DELETE", "/contents/%s" % path, json={"message": "price: delete " + lid, "sha": sha, "branch": _gh_cfg()[2]})
    except Exception:
        log.exception("gh_delete")


def _gh_files():
    r = _gh("GET", "/contents/data/prices", params={"ref": _gh_cfg()[2]})
    if r.status_code == 404:
        return []
    if r.status_code != 200:
        raise RuntimeError("GitHub %s" % r.status_code)
    return [f for f in r.json() if f.get("name", "").endswith(".json")]


def gh_sync():
    """При старте: Firestore пуст → восстановить из GitHub; в Firestore есть прайсы, которых нет на GitHub → выгрузить."""
    try:
        if not _gh_ready():
            return
        files = _gh_files()
        have = {f["name"][:-5] for f in files}
        restored = 0
        for f in files:
            lid = f["name"][:-5]
            if lid in LISTS:
                continue
            raw = requests.get("https://api.github.com/repos/%s/contents/%s" % (_gh_cfg()[0], f["path"]),
                               headers={"Authorization": "Bearer " + _gh_cfg()[1], "Accept": "application/vnd.github.raw+json"}, timeout=120)
            if raw.status_code != 200:
                continue
            d = json.loads(raw.content.decode("utf-8"))
            meta = d.get("meta") or {}
            _store(lid, meta, d.get("items") or [])
            restored += 1
        if restored:
            log.info("Прайс-листы восстановлены из GitHub: %d", restored)
            C["notify"]("Прайс-листы восстановлены из GitHub: %d файл(ов) (в Firestore их не было)." % restored, key="price-restore", every=0, icon="♻️")
        for lid in list(LISTS):
            if lid not in have:
                gh_save(lid)
        if not C["db"].collection("priceConfig").document("markup").get().to_dict():     # шкалы нет в Firestore — берём с GitHub или выгружаем
            g = requests.get("https://api.github.com/repos/%s/contents/data/price-markup.json" % _gh_cfg()[0],
                             headers={"Authorization": "Bearer " + _gh_cfg()[1], "Accept": "application/vnd.github.raw+json"}, timeout=60)
            if g.status_code == 200:
                d = json.loads(g.content.decode("utf-8"))
                MARKUP.update(on=bool(d.get("on", True)), tiers=sorted((float(a), float(b)) for a, b in d["tiers"]))
            _markup_save()
        if not CODES and not ACCESS:                                                      # доступ пользователей: восстановить с GitHub
            g = requests.get("https://api.github.com/repos/%s/contents/data/price-access.json" % _gh_cfg()[0],
                             headers={"Authorization": "Bearer " + _gh_cfg()[1], "Accept": "application/vnd.github.raw+json"}, timeout=60)
            if g.status_code == 200:
                d = json.loads(g.content.decode("utf-8"))
                with _ACC_LOCK:
                    CODES.update(d.get("codes") or {})
                    ACCESS.update(d.get("access") or {})
                for k in list(CODES):
                    _access_save(code=k)
                for k in list(ACCESS):
                    _access_save(uid=k)
                C["notify"]("Промокоды и доступ пользователей восстановлены из GitHub: кодов %d, пользователей %d." % (len(CODES), len(ACCESS)), key="promo-restore", every=0, icon="♻️")
        if not C["db"].collection("priceConfig").document("rate").get().to_dict():       # настройки курса: восстановить с GitHub
            g = requests.get("https://api.github.com/repos/%s/contents/data/price-rate.json" % _gh_cfg()[0],
                             headers={"Authorization": "Bearer " + _gh_cfg()[1], "Accept": "application/vnd.github.raw+json"}, timeout=60)
            if g.status_code == 200:
                d = json.loads(g.content.decode("utf-8"))
                RATE.update(manual=d.get("manual"), margin=float(d.get("margin", 0.05)))
                _rate_save()
    except Exception as e:
        _GH["err"] = str(e)[:150]
        log.exception("gh_sync")


# ═════════════════════════ хранение (Firestore) ═════════════════════════
def _norm(s):
    s = str(s or "").lower().replace("ё", "е")
    s = re.sub(r"\b(гигабайт\w*|гиг\w*)\b", "gb", s)
    s = re.sub(r"\b(терабайт\w*)\b", "tb", s)
    s = re.sub(r"\b(мегабайт\w*)\b", "mb", s)
    s = re.sub(r"(?<=\d)\s*(гб|gb|g)\b", "gb", s)
    s = re.sub(r"(?<=\d)\s*(мб|mb)\b", "mb", s)
    s = re.sub(r"(?<=\d)\s*(тб|tb)\b", "tb", s)
    s = re.sub(r"(?<=\d)\s*(ггц|ghz)\b", "ghz", s)
    s = re.sub(r"(?<=\d)\s*(мгц|mhz)\b", "mhz", s)
    s = re.sub(r"(?<=\d)\s*(мач|mah)\b", "mah", s)
    s = re.sub(r"(?<=\d)\s*(вт|w)\b", "w", s)
    s = re.sub(r"\bддр\s*(\d)", r"ddr\1", s)
    s = re.sub(r"\bддр\b", "ddr", s)
    s = re.sub(r"\b(ddr|gddr|lpddr)\s+(\d)", r"\1\2", s)
    s = re.sub(r"\b(гигабайт\w*|гиг\w*)\b", "gb", s)
    s = s.replace("\"", " inch ").replace("''", " inch ")
    s = re.sub(r"[^0-9a-zа-я.+]", " ", s)
    s = re.sub(r"(?<![0-9])\.|\.(?![0-9])", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _prep(items, lid, lname):
    for it in items:
        key = _norm(it["n"] + " " + it.get("a", ""))
        it["_k"] = key
        it["_c"] = key.replace(" ", "")
        it["_t"] = set(key.split())
        it["_l"] = lid
        it["_ln"] = lname


_TR = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "j", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l",
       "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh",
       "щ": "sh", "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "u", "я": "a", "ў": "u", "қ": "k", "ғ": "g", "ӣ": "i", "ҳ": "h", "ҷ": "j", "ӯ": "u"}
_SYN_GROUPS = [("принтер", "printer"), ("ноутбук", "laptop", "notebook"), ("монитор", "monitor"), ("мышь", "мышка", "mouse"),
               ("клавиатура", "keyboard"), ("процессор", "processor", "cpu"), ("видеокарта", "gpu", "videocard"),
               ("наушники", "headphones", "earphones"), ("телефон", "смартфон", "phone", "smartphone"), ("планшет", "tablet"),
               ("колонка", "колонки", "speaker", "speakers"), ("роутер", "router"), ("сканер", "scanner"), ("картридж", "cartridge"),
               ("кабель", "cable"), ("камера", "camera"), ("телевизор", "tv", "television"), ("зарядка", "зарядное", "charger"),
               ("мфу", "mfp"), ("флешка", "flash", "usb")]
_SYN = {w: g for g in _SYN_GROUPS for w in g}


def _translit(s):
    return "".join(_TR.get(ch, ch) for ch in s)


def _pkey(s):
    """Звуковой ключ слова: canon, kanon, кенон, канон → одно и то же (гласные сливаются, c/k, ph/f, w/v…)."""
    s = s.lower().replace("ph", "f").replace("ck", "k").replace("q", "k").replace("x", "ks").replace("w", "v").replace("y", "i")
    s = s.replace("ch", "h").replace("sh", "s").replace("kh", "h")
    s = re.sub(r"c(?=[ei])", "s", s).replace("c", "k").replace("h", "k")       # Logitech = логитек, Huawei = хуавей
    s = re.sub(r"[aeiou]+", "a", s)
    return re.sub(r"(.)\1+", r"\1", s)


def _rebuild_vocab():
    v, allt, ph, cnt = set(), set(), {}, {}
    for L in LISTS.values():
        for it in L["items"]:
            for t in it["_t"]:
                if len(t) >= 3 and t.isalpha() and t.isascii():
                    cnt[t] = cnt.get(t, 0) + 1
                if t in allt:
                    continue
                allt.add(t)
                if len(t) >= 4 and not t.isdigit():
                    v.add(t)
                if re.fullmatch(r"[a-z]{2,}", t):
                    ph.setdefault(_pkey(t), set()).add(t)
    VOCAB.clear()
    VOCAB.update(v)
    ALLTOK.clear()
    ALLTOK.update(allt)
    PHON.clear()
    PHON.update(ph)
    top = sorted(cnt, key=lambda w: -cnt[w])[:45]
    STT_HINT[0] = (", ".join(w.capitalize() if len(w) > 3 else w.upper() for w in top))[:420]


def _phon(word):
    return sorted(PHON.get(_pkey(word), ()))[:8]


def _expand(tokens):
    """Слова запроса → варианты написания: «кенон» → (кенон, canon), «принтер» → (принтер, printer), «мф3010» → (мф3010, mf3010)."""
    out = []
    for t in tokens:
        alts = list(_SYN.get(t, ()))
        if re.search(r"[а-яқғӣҳҷӯў]", t):
            tl = _translit(t)
            if re.search(r"\d", t):
                alts.append(tl)
            elif t not in ALLTOK:
                alts += _phon(tl)
        elif re.fullmatch(r"[a-z]{3,}", t) and t not in ALLTOK and not any(x.startswith(t) for x in ALLTOK):
            alts += _phon(t)
        alts = [a for a in dict.fromkeys(alts) if a != t]
        out.append((t,) + tuple(alts) if alts else t)
    return out


def load_all():
    """Загрузка всех прайсов из Firestore в память (при старте и после изменений)."""
    try:
        db = C["db"]
        _markup_load()
        _rate_load()
        _access_load()
        new = {}
        for d in db.collection("priceLists").stream():
            meta = d.to_dict() or {}
            items = []
            chunks = sorted(d.reference.collection("chunks").stream(), key=lambda c: int(c.id) if c.id.isdigit() else 0)
            for ch in chunks:
                items.extend((ch.to_dict() or {}).get("items") or [])
            _prep(items, d.id, meta.get("name") or d.id)
            new[d.id] = {"meta": meta, "items": items}
        with _LOCK:
            LISTS.clear()
            LISTS.update(new)
            _rebuild_vocab()
        _LOADED.update(ok=True, err="")
        log.info("Прайс-листы загружены: %d файлов, %d позиций", len(LISTS), sum(len(x["items"]) for x in LISTS.values()))
        if not _GH["at"]:
            _GH["at"] = time.time()
            threading.Thread(target=gh_sync, name="price-gh-sync", daemon=True).start()
    except Exception as e:
        _LOADED.update(ok=False, err=str(e)[:200])
        log.exception("price load")


def _lid(name):
    stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name.strip().lower())
    stem = re.sub(r"[\s_\-]*\(\d+\)$", "", stem)          # «price (1).xlsx» = тот же прайс
    return hashlib.sha1(stem.encode("utf-8")).hexdigest()[:10]


def _clean(it):
    return {k: v for k, v in it.items() if not k.startswith("_")}


def _delete_list_docs(lid):
    db = C["db"]
    ref = db.collection("priceLists").document(lid)
    for ch in ref.collection("chunks").stream():
        ch.reference.delete()
    ref.delete()


def save_list(name, items, cur, method, by):
    """Сохраняет прайс; одноимённый заменяется. Возвращает (lid, сколько_было)."""
    lid = _lid(name)
    old = len(LISTS.get(lid, {}).get("items") or [])
    clean = [_clean(i) for i in items]
    for it in clean:
        for p in it["x"]:
            p["c"] = p.get("c") or cur
    meta = {"name": name[:120], "count": len(clean), "currency": cur, "method": method, "updatedAt": int(time.time() * 1000), "by": by}
    _store(lid, meta, clean)
    return lid, old


def _store(lid, meta, clean):
    """Запись прайса в Firestore (кусками) и в память."""
    ref = C["db"].collection("priceLists").document(lid)
    for ch in ref.collection("chunks").stream():
        ch.reference.delete()
    n_chunks = 0
    for i in range(0, len(clean), CHUNK):
        ref.collection("chunks").document(str(n_chunks)).set({"items": clean[i:i + CHUNK]})
        n_chunks += 1
    meta = dict(meta, count=len(clean), chunks=n_chunks)
    ref.set(meta)
    it2 = [dict(i) for i in clean]
    _prep(it2, lid, meta.get("name") or lid)
    with _LOCK:
        LISTS[lid] = {"meta": meta, "items": it2}
        _rebuild_vocab()


def delete_list(lid):
    _delete_list_docs(lid)
    with _LOCK:
        LISTS.pop(lid, None)
        _rebuild_vocab()


# ═════════════════════════ поиск ═════════════════════════
def _digit_in(q, x):
    """Число q внутри модели x: 3010 → mf3010, 16 → 16gb (по краям только буквы)."""
    i = x.find(q)
    while i >= 0:
        a, b = x[:i], x[i + len(q):]
        if (not a or a.isalpha()) and (not b or b.isalpha()):
            return True
        i = x.find(q, i + 1)
    return False


def _tok_match(q, it):
    """Подходит ли слово запроса q (или кортеж вариантов написания) к позиции. 2 — точное, 1 — по части слова, 0 — нет."""
    if isinstance(q, tuple):
        return max(_tok_match(a, it) for a in q)
    t = it["_t"]
    if q in t:
        return 2
    if q.isdigit():
        if len(q) < 3:
            return 1 if any(x.startswith(q) and x[len(q):].isalpha() for x in t) else 0
        return 1 if any(_digit_in(q, x) for x in t) else 0
    if len(q) >= 3 and any(x.startswith(q) for x in t):
        return 1
    if len(q) == 2 and q.isalpha() and any(x.startswith(q) and x[2:3].isdigit() for x in t):      # «mf» → mf3010
        return 1
    if len(q) >= 4 and q in it["_k"]:
        return 1
    if len(q) >= 5 and re.search(r"\d", q) and q in it["_c"]:                                       # «mf3010» ↔ «MF 3010»
        return 1
    return 0


def _run(tokens, need_all=True, skip=0):
    res = []
    with _LOCK:
        lists = list(LISTS.values())
    for L in lists:
        for it in L["items"]:
            sc = [_tok_match(q, it) for q in tokens]
            miss = sum(1 for s in sc if s == 0)
            if miss > (0 if need_all else skip):
                continue
            exact = sum(1 for s in sc if s == 2)
            price = min((p["v"] for p in it["x"]), default=1e18)
            res.append((miss, -exact, len(it["_t"]), price, it))
    res.sort(key=lambda r: r[:4])
    return [r[4] for r in res]


_SPEC = re.compile(r"^\d+(\.\d+)?(gb|tb|mb|mhz|ghz|hz|w|mah|mm|cm|inch|v|a)?$")


def _spec_val(tok):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([a-z]*)", tok)
    return (float(m.group(1)), m.group(2)) if m else None


def _spec_dist(specs, it):
    """Насколько характеристики позиции (объём, частота…) далеки от запрошенных: 0 — совпали. Второе число: 1, если позиция «меньше» запрошенного."""
    import math
    dist, below = 0.0, 0
    for sp in specs:
        qv = _spec_val(sp)
        if not qv or qv[0] <= 0:
            continue
        best, bb = 5.0, 0
        for t in it["_t"]:
            iv = _spec_val(t)
            if iv and iv[1] == qv[1] and iv[0] > 0:
                d = abs(math.log(iv[0] / qv[0]))
                if d < best:
                    best, bb = d, 1 if iv[0] < qv[0] else 0
        dist += best
        below += bb
    return round(dist, 3), below


def _alternatives(tokens):
    """Точного товара нет → позиции той же серии (все «смысловые» слова запроса: ddr5, бренд, модель), ближайшие по характеристикам первыми."""
    core = [t for t in tokens if isinstance(t, tuple) or not _SPEC.match(t)]
    specs = [t for t in tokens if isinstance(t, str) and _SPEC.match(t)]
    if not core:
        return []
    allow = 0 if len(core) == 1 else 1
    out = []
    with _LOCK:
        lists = list(LISTS.values())
    for L in lists:
        for it in L["items"]:
            miss = sum(1 for q in core if _tok_match(q, it) == 0)
            if miss > allow:
                continue
            d, below = _spec_dist(specs, it)
            price = min((p["v"] for p in it["x"]), default=1e18)
            out.append((miss, d, below, price, it))
    out.sort(key=lambda r: r[:4])
    return [r[4] for r in out[:40]]


def search(query):
    """→ (результаты, пояснение|None, вид). вид: "exact" — найдено; "alt" — такого нет, это ближайшие варианты.
    Порядок: точное совпадение всех слов → исправление опечаток → ближайшие варианты."""
    tokens = _norm(query).split()
    if not tokens:
        return [], None, "exact"
    ex = _expand(tokens)
    res = _run(ex)
    if res:
        return res, None, "exact"
    fixed, changed = [], False
    for t in tokens:
        if t.isdigit() or len(t) < 4 or t in VOCAB or t in _SYN or re.search(r"[а-я]", t):
            fixed.append(t)
            continue
        m = difflib.get_close_matches(t, list(VOCAB), n=1, cutoff=0.8)
        fixed.append(m[0] if m else t)
        changed = changed or bool(m)
    if changed:
        res = _run(_expand(fixed))
        if res:
            return res, "Возможно, вы имели в виду: <b>%s</b>" % _esc(" ".join(fixed)), "exact"
    return _alternatives(ex), None, "alt"


def _price_text(it, admin=False):
    """Клиенту — цена с наценкой; админу — «цена (закуп X)»."""
    def one(p):
        c = p.get("c") or ""
        s = sale_price(p["v"], c)
        t = "%s<b>%s %s</b>" % ((_esc(p["l"]) + " ") if p.get("l") else "", _fmt(s), _esc(c))
        return t + (" <i>(закуп %s)</i>" % _fmt(p["v"]) if admin and s != p["v"] else "")
    return " · ".join(one(p) for p in it["x"])


def _price_block(it, admin, rate):
    """Строки цены: «Цена 💲: 85 USD» и «Цена TJS: 794.75 TJS» (по сегодняшнему курсу)."""
    many = len(it["x"]) > 1
    out = []
    for p in it["x"]:
        c = (p.get("c") or "").upper()
        s = sale_price(p["v"], c)
        lab = ("<i>%s</i> · " % _esc(p["l"])) if (many and p.get("l")) else ""
        if c == "USD":
            ln = "%sЦена 💲: <b>%s USD</b>" % (lab, _fmt(s))
            if admin and s != p["v"]:
                ln += " <i>(закуп %s)</i>" % _fmt(p["v"])
            out.append(ln)
            if rate:
                out.append("%sЦена TJS: <b>%s TJS</b>" % (lab, _fmt(round(s * rate, 2))))
        else:
            out.append("%sЦена: <b>%s %s</b>" % (lab, _fmt(s), _esc(c)))
    return out


def _item_line(n, it, show_list, admin=False, rate=None):
    s = "<b>%d. %s</b>\n" % (n, _esc(it["n"])) + "\n".join(_price_block(it, admin, rate))
    sub = []
    if it.get("a"):
        sub.append("арт. " + _esc(it["a"]))
    if it.get("q"):
        sub.append("в наличии: " + _esc(it["q"]))
    if show_list:
        sub.append("📄 " + _esc(it["_ln"]))
    return s + (("\n" + " · ".join(sub)) if sub else "")


def _results_msg(chat, query, res, note, start, kind="exact"):
    admin = _is_admin(chat)
    chunk = res[start:start + SHOW]
    lists = {it["_l"] for it in res}
    ri = rate_info() if any((p.get("c") or "").upper() == "USD" for it in chunk for p in it["x"]) else None
    rate = ri["rate"] if ri else None
    if start == 0 and kind == "alt":
        head = "<b>Этот товар нет в наличии ❌</b>\n«%s»\n\nЕсть такие варианты:" % _esc(query)
    elif start == 0:
        head = "<b>Товар найден ✅</b>" if len(res) == 1 else "<b>Товар найден ✅</b> — вариантов: %d" % len(res)
    else:
        head = "Продолжение (%d–%d из %d)" % (start + 1, start + len(chunk), len(res))
    body = "\n\n".join(_item_line(start + i + 1, it, len(lists) > 1, admin, rate) for i, it in enumerate(chunk))
    foot = ""
    if len(lists) == 1 and start == 0 and kind == "exact":
        foot = "\n\n📄 " + _esc(res[0]["_ln"])
    if ri:
        foot += "\n\n💱 Курс на %s: 1$ = %s TJS" % (_esc(ri["date"] or "сегодня"), _fmtr(ri["rate"]))
    msg = "\n\n".join(x for x in ((head, note) if note and start == 0 else (head,)))
    msg += "\n\n" + body + foot
    rest = len(res) - start - len(chunk)
    kb = _kb([[_btn("⬇️ Показать ещё (%d)" % rest, "m")]]) if rest > 0 else None
    if rest > 0 and start == 0 and kind == "exact":
        msg += "\n\nУточните запрос (бренд, объём, модель), чтобы сузить список."
    return msg, kb


def on_text(chat, text, user=None):
    """Сообщение пользователя: есть доступ → поиск цены; нет → проверка промокода. True — ответили."""
    q = text.strip()
    if has_access(chat):
        if _code_like(q) and q.upper() in CODES:      # свой код прислали повторно
            return activate(chat, q, user) is not None
        return _answer(chat, q)
    if _code_like(q):
        r = activate(chat, q, user)
        if r is not None:
            return True
        _say(chat, "❌ Промокод не найден. Проверьте код и отправьте ещё раз.\nПрайс-цены доступны по промокоду — его выдаёт администратор.")
        return True
    with _LOCK:
        have = any(L["items"] for L in LISTS.values())
    if have and len(_norm(q)) >= 2 and len(q) <= 120 and search(q)[0]:
        _say(chat, "🔒 Прайс-цены доступны по промокоду.\nПолучите промокод у администратора и отправьте его мне сообщением.")
        return True
    return False


def _answer(chat, text):
    """Текст клиента с доступом → поиск по прайсам. True — ответили."""
    with _LOCK:
        have = any(L["items"] for L in LISTS.values())
    if not have:
        return False
    q = text.strip()
    low = q.lower()
    if len(q) > 120 or len(_norm(q)) < 2 or re.fullmatch(r"\+?\d[\d\s\-()]{6,}", q):
        return False
    if re.fullmatch(r"(привет\w*|салом\w*|ассалом\w*|здравствуй\w*|добр\w+ (день|вечер|утро)|hi|hello|hey|спасибо|рахмат|ок|окей|ok|да|нет|благодарю)[\s!.?]*", low):
        _say(chat, "Здравствуйте! 👋 Напишите название товара — например, <code>DDR5 16GB</code> — и я найду цену в прайс-листах.")
        return True
    res, note, kind = search(q)
    if not res:
        _say(chat, "<b>Этот товар нет в наличии ❌</b>\nПохожих позиций в прайс-листах тоже не нашёл.\nПопробуйте написать иначе: бренд, модель или объём, например <code>DDR5 16GB</code>.")
        return True
    LAST[chat] = {"res": res, "i": SHOW, "q": q, "kind": kind}
    msg, kb = _results_msg(chat, q, res, note, 0, kind)
    _say(chat, msg, **({"reply_markup": kb} if kb else {}))
    return True


# ═════════════════════════ голосовые сообщения ═════════════════════════
_D_RU = {"ноль": "0", "нуль": "0", "один": "1", "одна": "1", "два": "2", "две": "2", "три": "3", "четыре": "4", "пять": "5", "шесть": "6", "семь": "7", "восемь": "8", "девять": "9"}
_D_EN = {"zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"}
_L_RU = {"эм": "m", "эф": "f", "эс": "s", "эй": "a", "би": "b", "си": "c", "ди": "d", "джи": "g", "эйч": "h", "джей": "j", "кей": "k", "эл": "l", "эн": "n",
         "пи": "p", "ар": "r", "ти": "t", "ви": "v", "икс": "x", "зед": "z", "зет": "z"}
_TEENS = {"десять": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16,
          "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19}
_TENS = {"двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80, "девяносто": 90}
_HUND = {"сто": 100, "двести": 200, "триста": 300, "четыреста": 400, "пятьсот": 500, "шестьсот": 600, "семьсот": 700, "восемьсот": 800, "девятьсот": 900}
_THOU = ("тысяча", "тысячи", "тысяч")
_BIG = set(_TEENS) | set(_TENS) | set(_HUND) | set(_THOU)
_STT_BAD = re.compile(r"субтитр|продолжение следует|спасибо за просмотр|thanks for watching|amara\.org|подписывайтесь", re.I)


def _cat(w):
    if w in _D_RU:
        return "Z" if _D_RU[w] == "0" else "U"
    if w in _TEENS:
        return "T"
    if w in _TENS:
        return "D"
    if w in _HUND:
        return "H"
    return "K" if w in _THOU else None


def _val(w):
    return int(_D_RU.get(w) or _TEENS.get(w) or _TENS.get(w) or _HUND.get(w) or 0)


def _say_numbers(words):
    """Числа словами по-русски → список чисел: «пять шестнадцать» → [5, 16], «три тысячи десять» → [3010], «сто двадцать восемь» → [128]."""
    nums, total, grp, last = [], 0, 0, None
    for w in words:
        c = _cat(w)
        if c == "K":
            total += (grp or 1) * 1000
            grp, last = 0, "K"
            continue
        ok = last in (None, "K") or (last == "H" and c in ("D", "T", "U")) or (last == "D" and c == "U")
        if not ok:
            nums.append(total + grp)
            total = grp = 0
        grp += _val(w)
        last = c
    nums.append(total + grp)
    return nums


def spoken_fix(text):
    """Сказанное словами → как пишут: «эм эф три ноль один ноль» → «mf3010», «три тысячи десять» → «3010», «шестнадцать» → «16».
    Обычные слова и числа (DDR5 16GB, «ddr 4 8 gb») не трогает."""
    toks = re.sub(r"[,.!?;:«»\"“”]+", " ", text).split()
    out, run = [], []

    def flush():
        low = [t.lower() for t in run]
        k = 0
        while k < len(low) and low[k] in _L_RU:
            k += 1
        letters = "".join(_L_RU[w] for w in low[:k])
        rest = low[k:]
        if rest and all(w in _D_RU or w in _BIG for w in rest):
            if any(w in _BIG for w in rest):
                nums = [str(n) for n in _say_numbers(rest)]
            elif len(rest) >= 3 or any(_D_RU[w] == "0" for w in rest):     # «три ноль один ноль» — цифра за цифрой
                nums = ["".join(_D_RU[w] for w in rest)]
            else:                                                            # «пять восемь» — два отдельных числа (ddr5, 8gb)
                nums = [_D_RU[w] for w in rest]
            nums[0] = letters + nums[0]
            out.extend(nums)
        else:
            words = [t for t in run if t.lower() in _D_RU or t.lower() in _D_EN or t.lower() in _L_RU]
            lit = len(run) >= 3 and all(re.fullmatch(r"\d", t) for t in run)
            if (len(run) >= 2 and len(words) >= 2) or lit:
                out.append("".join(_D_RU.get(t.lower()) or _D_EN.get(t.lower()) or _L_RU.get(t.lower()) or t for t in run))
            else:
                out.extend(run)
        run.clear()
    for t in toks:
        tl = t.lower()
        if tl in _D_RU or tl in _D_EN or tl in _L_RU or tl in _BIG or re.fullmatch(r"\d", t):
            run.append(t)
        else:
            flush()
            out.append(t)
    flush()
    return " ".join(out)

HERE = os.path.dirname(os.path.abspath(__file__))
VOSK_URL = (os.environ.get("VOSK_MODEL_URL") or "https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip").strip()
_VOSK = {"model": None, "state": "", "err": "", "lock": threading.Lock()}


class NotReady(Exception):
    pass


def vosk_available():
    try:
        import vosk  # noqa: F401
        return True
    except Exception:
        return False


def _vosk_dir():
    return (os.environ.get("VOSK_MODEL_PATH") or "").strip() or os.path.join(os.environ.get("DATA_DIR") or os.path.join(HERE, "data"), "vosk-model-ru")


def vosk_prepare():
    """Фон: скачать модель (один раз, ~45 МБ) и загрузить в память."""
    with _VOSK["lock"]:
        if _VOSK["state"] in ("downloading", "loading", "ready"):
            return
        _VOSK["state"] = "downloading"
    try:
        d = _vosk_dir()
        if not os.path.isdir(os.path.join(d, "am")):
            log.info("Vosk: скачиваю модель %s", VOSK_URL)
            os.makedirs(os.path.dirname(d) or ".", exist_ok=True)
            tmp = d + ".zip"
            with requests.get(VOSK_URL, stream=True, timeout=120) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for ch in r.iter_content(1 << 20):
                        f.write(ch)
            ex = d + ".extract"
            shutil.rmtree(ex, ignore_errors=True)
            with zipfile.ZipFile(tmp) as z:
                z.extractall(ex)
            inner = [os.path.join(ex, x) for x in os.listdir(ex) if os.path.isdir(os.path.join(ex, x))]
            shutil.rmtree(d, ignore_errors=True)
            shutil.move(inner[0] if inner else ex, d)
            shutil.rmtree(ex, ignore_errors=True)
            os.remove(tmp)
        _VOSK["state"] = "loading"
        from vosk import Model, SetLogLevel
        SetLogLevel(-1)
        _VOSK["model"] = Model(d)
        _VOSK["state"] = "ready"
        _VOSK["err"] = ""
        log.info("Vosk: модель готова (%s)", d)
    except Exception as e:
        _VOSK["state"] = "error"
        _VOSK["err"] = str(e)[:200]
        log.exception("vosk prepare")


def _decode_audio(raw):
    """Telegram-голосовое (ogg/opus) → PCM 16 кГц моно 16 бит. Сначала ffmpeg (если есть), иначе soundfile+numpy."""
    if shutil.which("ffmpeg"):
        p = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"], input=raw, capture_output=True, timeout=60)
        if p.returncode == 0 and p.stdout:
            return p.stdout
    import numpy as np
    import soundfile as sf
    data, sr = sf.read(io.BytesIO(raw), dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if sr != 16000:
        if sr % 16000 == 0:
            f = sr // 16000
            mono = mono[:len(mono) // f * f].reshape(-1, f).mean(axis=1)
        else:
            mono = np.interp(np.linspace(0, len(mono) - 1, int(len(mono) * 16000 / sr)), np.arange(len(mono)), mono)
    return (np.clip(mono, -1, 1) * 32767).astype("int16").tobytes()


def _vosk_transcribe(raw):
    if _VOSK["state"] == "error":
        raise RuntimeError("модель распознавания не загрузилась: " + _VOSK["err"])
    if _VOSK["state"] != "ready":
        threading.Thread(target=vosk_prepare, name="vosk-prepare", daemon=True).start()
        raise NotReady()
    from vosk import KaldiRecognizer
    pcm = _decode_audio(raw)
    rec = KaldiRecognizer(_VOSK["model"], 16000)
    parts = []
    for i in range(0, len(pcm), 8000):
        if rec.AcceptWaveform(pcm[i:i + 8000]):
            parts.append(json.loads(rec.Result()).get("text", ""))
    parts.append(json.loads(rec.FinalResult()).get("text", ""))
    return " ".join(p for p in parts if p).strip()


def stt_backend():
    """«cloud» — Whisper по ключу (точнее), «vosk» — распознавание на самом сервере без ключей, None — голос недоступен."""
    if (os.environ.get("STT_ENGINE") or "").lower() != "vosk" and stt_config():
        return "cloud"
    return "vosk" if vosk_available() else None


def stt_config():
    g, o = os.environ.get("GROQ_API_KEY", "").strip(), os.environ.get("OPENAI_API_KEY", "").strip()
    if g:
        return "https://api.groq.com/openai/v1/audio/transcriptions", g, (os.environ.get("STT_MODEL") or "whisper-large-v3-turbo").strip()
    if o:
        return "https://api.openai.com/v1/audio/transcriptions", o, (os.environ.get("STT_MODEL") or "whisper-1").strip()
    return None


def transcribe(raw, filename="voice.ogg"):
    if stt_backend() == "vosk":
        return _vosk_transcribe(raw)
    cfg = stt_config()
    if not cfg:
        raise RuntimeError("не задан GROQ_API_KEY / OPENAI_API_KEY")
    url, key, model = cfg
    data = {"model": model, "response_format": "json", "temperature": "0"}
    if STT_HINT[0]:
        data["prompt"] = "Названия товаров, бренды и модели: " + STT_HINT[0]
    if os.environ.get("STT_LANG", "").strip():
        data["language"] = os.environ["STT_LANG"].strip()
    r = requests.post(url, headers={"Authorization": "Bearer " + key}, data=data, files={"file": (filename, raw, "audio/ogg")}, timeout=90)
    if r.status_code != 200:
        raise RuntimeError("распознавание: HTTP %s %s" % (r.status_code, r.text[:150]))
    return (r.json().get("text") or "").strip()


def on_voice(chat, m):
    """Голосовое сообщение → текст → обычный поиск. True — обработали."""
    v = m.get("voice") or m.get("audio") or {}
    if not v.get("file_id"):
        return False
    if not m.get("voice") and (v.get("duration") or 0) > 90:       # длинные аудиофайлы (музыка и т.п.) — не наше
        return False
    if not has_access(chat):
        with _LOCK:
            have = any(L["items"] for L in LISTS.values())
        if have:
            _say(chat, "🔒 Прайс-цены доступны по промокоду.\nПолучите промокод у администратора и отправьте его мне сообщением.")
            return True
        return False
    if not stt_backend():
        _say(chat, ("🎙 Голосовые не включены: на сервере не установлен движок распознавания. Обновите <code>requirements.txt</code> (vosk, soundfile, numpy) и перезапустите бота — "
                    "модель (~45 МБ) скачается сама. Либо задайте <code>GROQ_API_KEY</code>.\n\nА пока напишите название товара текстом."
                    if _is_admin(chat) else "🎙 Пока не могу распознать голос — напишите название товара текстом, например <code>DDR5 16GB</code>."))
        return True
    if (v.get("duration") or 0) > 60:
        _say(chat, "🎙 Сообщение слишком длинное. Скажите только название товара (до 1 минуты) или напишите текстом.")
        return True
    threading.Thread(target=_voice_job, args=(chat, v["file_id"]), name="price-voice", daemon=True).start()
    return True


def _voice_job(chat, file_id):
    try:
        try:
            C["tg"]("sendChatAction", chat_id=chat, action="typing")
        except Exception:
            pass
        raw = _download(file_id)
        if not raw:
            return _say(chat, "❌ Не удалось получить голосовое сообщение. Попробуйте ещё раз или напишите текстом.")
        text = transcribe(raw)
        text = spoken_fix(text).strip(" .,!?")
        if len(text) < 2 or _STT_BAD.search(text):
            return _say(chat, "🎙 Не расслышал. Повторите название товара ещё раз или напишите текстом.")
        _say(chat, "🎙 Вы сказали: <b>%s</b>" % _esc(text))
        if not _answer(chat, text):
            _say(chat, "Прайс-листы пока не загружены.")
    except NotReady:
        _say(chat, "🎙 Модуль распознавания речи запускается (первый запуск — модель скачивается, 1–2 минуты). Повторите голосовое чуть позже или напишите название текстом.")
    except Exception as e:
        log.exception("voice")
        _say(chat, "❌ Не получилось распознать голос: <code>%s</code>\nНапишите название товара текстом." % _esc(str(e)[:150]))


# ═════════════════════════ загрузка админом ═════════════════════════
def _download(file_id):
    if str(file_id).startswith("wa:"):
        import wa_channel
        return wa_channel.download_media(file_id)
    r = C["tg"]("getFile", file_id=file_id)
    if not r or not r.get("file_path"):
        return None
    try:
        resp = requests.get("https://api.telegram.org/file/bot%s/%s" % (C["token"], r["file_path"]), timeout=180)
        return resp.content if resp.status_code == 200 else None
    except Exception as e:
        log.warning("download: %s", e)
        return None


def _wants(m):
    return bool(re.search(r"прайс|price", (m.get("caption") or ""), re.I))


def on_document(chat, m):
    """Админ прислал файл. True — это прайс-лист (обрабатываем)."""
    if not _is_admin(chat):
        return False
    doc = m.get("document") or {}
    name = doc.get("file_name") or "price"
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    if not (ext in EXT_OK or (ext in EXT_CAPTION and _wants(m))):
        return False
    caption = (m.get("caption") or "").strip()
    threading.Thread(target=_job, args=(chat, name, doc["file_id"], caption, doc.get("file_size")), name="price-import", daemon=True).start()
    return True


def on_photo(chat, m):
    """Фото прайс-листа с подписью «прайс» (читает ИИ)."""
    if not _is_admin(chat) or not _wants(m) or not m.get("photo"):
        return False
    ph = sorted(m["photo"], key=lambda p: p.get("file_size") or 0)[-1]
    threading.Thread(target=_job, args=(chat, "photo-%s.jpg" % time.strftime("%Y%m%d-%H%M"), ph["file_id"], (m.get("caption") or ""), ph.get("file_size")), name="price-import", daemon=True).start()
    return True


def _job(chat, name, file_id, caption, size):
    try:
        if not _LOADED["ok"]:
            load_all()
        if not _LOADED["ok"]:
            return _say(chat, "❌ Не могу открыть хранилище прайсов (Firebase): <code>%s</code>" % _esc(_LOADED["err"]))
        _say(chat, "⏳ Читаю прайс-лист <code>%s</code>…" % _esc(name))
        raw = _download(file_id)
        if raw is None:
            return _say(chat, "❌ Не удалось скачать файл. Telegram разрешает боту брать файлы только до 20 МБ — разделите прайс на части.")
        ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
        lname = name
        cap_name = re.sub(r"(?i)\b(прайс[\w\-]*|price[\w\-]*)\b", "", caption).strip(" :-—,.")
        if cap_name and len(cap_name) <= 60:
            lname = cap_name + "." + ext if ext else cap_name      # подпись = имя прайса (например «Alif»)
        r, ai_used, err = None, False, None
        if ext in ("jpg", "jpeg", "png", "webp"):
            r = {"items": [], "method": "", "cur": DEFAULT_CUR, "cols": "", "skipped": 0}
        else:
            try:
                r = parse_file(name, raw, _cur_of(caption))
            except Exception as e:
                log.exception("parse %s", name)
                err = str(e)[:200]
                r = {"items": [], "method": "", "cur": DEFAULT_CUR, "cols": "", "skipped": 0}
        if len(r["items"]) < 3 and ai_enabled():
            _say(chat, "🤖 Таблицу не удалось разобрать обычным способом — читаю файл с помощью ИИ (это может занять пару минут)…")
            try:
                items = ai_parse(name, raw, r.get("text_lines"), r["cur"])
                if len(items) > len(r["items"]):
                    cur = max({(i["x"][0].get("c") or "") for i in items}, key=lambda c: sum(1 for i in items if (i["x"][0].get("c") or "") == c))
                    r.update(items=items, method="ИИ", cols="", cur=cur or r["cur"])
                    ai_used = True
            except Exception as e:
                log.exception("ai parse")
                err = str(e)[:200]
        items = r["items"]
        if not items:
            hint = "" if ai_enabled() else "\n\nДля сканов, фото и нестандартных файлов добавьте переменную <code>ANTHROPIC_API_KEY</code> — тогда прайс прочитает ИИ."
            return _say(chat, "❌ В файле <code>%s</code> не нашёл позиций с ценами.%s%s\n\nПроверьте, что в файле есть столбцы с названием и ценой." % (
                _esc(name), ("\nОшибка: <code>%s</code>" % _esc(err)) if err else "", hint))
        who = "admin:%s" % chat
        lid, old = save_list(lname, items, r["cur"], r["method"] or "ИИ", who)
        gh_note = gh_save(lid)
        sample = "\n".join("• %s — %s" % (_esc(it["n"][:70]), _price_text(it, True)) for it in items[:3])
        msg = "✅ <b>Прайс-лист %s</b>: «%s»\nПозиций: <b>%d</b>%s · валюта: %s\nСпособ: %s\n" % (
            "обновлён" if old else "загружен", _esc(lname), len(items), (" (было %d)" % old) if old else "", _esc(r["cur"]), _esc(r["method"] or "ИИ"))
        if r.get("cols"):
            msg += "Колонки: %s\n" % _esc(r["cols"])
        if MARKUP["on"]:
            if (r["cur"] or "").upper() == MARKUP["cur"]:
                msg += "💲 Наценка применена (клиенты видят цену с надбавкой, /markup — шкала)\n"
            else:
                msg += "💲 Наценка НЕ применена: валюта прайса %s, а шкала — для USD. Если цены в долларах, отправьте файл снова с подписью «прайс usd».\n" % _esc(r["cur"])
        if r.get("skipped"):
            msg += "Пропущено строк без цены: %d\n" % r["skipped"]
        msg += "\nПримеры:\n%s\n\nТеперь пользователи могут написать боту, например: <code>%s</code>" % (sample, _esc(" ".join(items[0]["n"].split()[:3])))
        if gh_note:
            msg += "\n" + gh_note
        if ai_used:
            msg += "\n\n🤖 Файл прочитан ИИ — выборочно проверьте цены."
        _say(chat, msg, reply_markup=_kb([[_btn("🗑 Удалить этот прайс", "d:" + lid), _btn("💰 Все прайсы", "l")]]))
    except Exception as e:
        log.exception("price job")
        _say(chat, "❌ Ошибка при чтении прайса: <code>%s</code>" % _esc(str(e)[:300]))


# ═════════════════════════ панель админа, команды, кнопки ═════════════════════════
HELP = ("Отправьте боту файл прайс-листа — <b>PDF, Excel (.xlsx/.xls), CSV, Word (.docx), TXT</b> — бот сам найдёт названия и цены.\n"
        "• Файл с тем же именем <b>заменит</b> старый прайс (обновление цен).\n"
        "• Хотите дать прайсу своё имя — подпишите файл: <code>прайс Alif</code>.\n"
        "• Фото или скан прайса: приложите с подписью <code>прайс</code> (нужен ANTHROPIC_API_KEY).\n"
        "• JSON/ZIP/DOC принимаются как прайс, только если в подписи есть слово «прайс».")


def panel(chat):
    with _LOCK:
        ls = sorted(LISTS.items(), key=lambda kv: -(kv[1]["meta"].get("updatedAt") or 0))
    total = sum(len(v["items"]) for _k, v in ls)
    if not _LOADED["ok"]:
        txt = "<b>💰 Прайс-листы</b>\n⚠️ Хранилище пока не загрузилось: <code>%s</code>\n\n" % _esc(_LOADED["err"] or "идёт загрузка…")
    elif not ls:
        txt = "<b>💰 Прайс-листы</b>\nПока ничего не загружено.\n\n"
    else:
        rows = []
        for i, (k, v) in enumerate(ls[:25], 1):
            m = v["meta"]
            dt = datetime.fromtimestamp((m.get("updatedAt") or 0) / 1000).strftime("%d.%m.%Y") if m.get("updatedAt") else ""
            rows.append("%d. %s — %d поз. · %s · %s" % (i, _esc(m.get("name") or k), len(v["items"]), _esc(m.get("currency") or ""), dt))
        txt = "<b>💰 Прайс-листы</b>\nФайлов: %d · позиций: %d\n\n%s\n\n" % (len(ls), total, "\n".join(rows))
    txt += "🎟 Доступ по промокодам: %d польз. · кодов: %d — /promo\n" % (len(ACCESS), len(CODES))
    txt += "💲 Наценка: %s — /markup\n" % ("включена" if MARKUP["on"] else "выключена")
    ri = rate_info()
    txt += "💱 Курс: %s — /rate\n" % ("1$ = %s TJS" % _fmtr(ri["rate"]) if ri else "не получен")
    txt += "☁️ Копия на GitHub: %s\n\n" % _esc(gh_status())
    txt += HELP
    kb = [[_btn("🗑 " + (v["meta"].get("name") or k)[:30], "d:" + k)] for k, v in ls[:25]]
    kb.append([_btn("🎟 Промокоды (доступ клиентов)", "pm")])
    kb.append([{"text": "⬅️ Меню", "callback_data": "bt:menu"}])
    _say(chat, txt, reply_markup=_kb(kb))


def command(chat, cmd, text=""):
    if cmd == "/promo":
        promo_command(chat, text if text.startswith("/") else "/promo " + text)
        return True
    if cmd == "/rate":
        rate_command(chat, text if text.startswith("/") else "/rate " + text)
        return True
    if cmd == "/markup":
        if _is_admin(chat):
            markup_command(chat, text if text.startswith("/") else "/markup " + text)
        return True
    if cmd not in ("/price", "/prices", "/pricelist"):
        return False
    parts = text.split(None, 1)
    q = parts[1].strip() if len(parts) > 1 else ""
    if q:
        if not on_text(chat, q):
            _say(chat, "Прайс-листы пока не загружены.")
        return True
    if _is_admin(chat):
        panel(chat)
    else:
        _say(chat, "Напишите название товара — например, <code>DDR5 16GB</code> — и я найду цену в прайс-листах." if has_access(chat)
             else "🔒 Прайс-цены доступны по промокоду. Отправьте промокод сообщением.")
    return True


def callback(cb, arg):
    chat = cb["from"]["id"]
    act, _, rest = arg.partition(":")
    ans = lambda t="", a=False: C["tg"]("answerCallbackQuery", callback_query_id=cb["id"], text=t[:190], show_alert=a)
    if act == "m":                                   # «Показать ещё» — только с доступом
        if not has_access(chat):
            return ans("Нужен промокод", True)
        st = LAST.get(chat)
        if not st:
            return ans("Запрос устарел — отправьте его снова", True)
        ans()
        msg, kb = _results_msg(chat, st["q"], st["res"], None, st["i"], st.get("kind", "exact"))
        st["i"] += SHOW
        C["tg"]("sendMessage", chat_id=chat, text=msg[:3990], parse_mode="HTML", disable_web_page_preview=True, **({"reply_markup": kb} if kb else {}))
        return
    if not _is_admin(chat):
        return ans("Только для администратора", True)
    if act == "l":
        ans()
        return panel(chat)
    if act == "pm":
        ans()
        return promo_panel(chat)
    if act == "cn":
        ans()
        return _say(chat, _code_msg(_new_code(int(rest), None, chat)))
    if act in ("ct", "cd"):
        if rest not in CODES:
            return ans("Промокод не найден", True)
        ans()
        if act == "cd":
            CODES.pop(rest)
            _access_save(code=rest, delete=True)
        else:
            CODES[rest]["active"] = not CODES[rest].get("active", True)
            _access_save(code=rest)
        return promo_panel(chat)
    if act == "d":
        L = LISTS.get(rest)
        if not L:
            return ans("Прайс уже удалён", True)
        ans()
        return _say(chat, "Удалить прайс-лист «%s» (%d позиций)?" % (_esc(L["meta"].get("name") or rest), len(L["items"])),
                    reply_markup=_kb([[_btn("🗑 Да, удалить", "dy:" + rest), _btn("✖️ Отмена", "l")]]))
    if act == "dy":
        L = LISTS.get(rest)
        if not L:
            return ans("Прайс уже удалён", True)
        name = L["meta"].get("name") or rest
        delete_list(rest)
        gh_delete(rest)
        ans("Удалено")
        _say(chat, "🗑 Прайс-лист «%s» удалён." % _esc(name))
        return panel(chat)
    ans()
