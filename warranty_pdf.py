"""Гарантийный талон (PDF) на сервере: тот же макет, что в мини-аппе, собирается без браузера.

Нужны: reportlab, pillow. Шрифты и картинки лежат в папке warranty_assets рядом с этим файлом.
"""
import os
from datetime import datetime
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(HERE, "warranty_assets")
GOLD = colors.HexColor("#E8A317")
INK = colors.HexColor("#1A1A2E")
MUTED = colors.HexColor("#6B6B7B")
LINE = colors.HexColor("#E8DFC4")
BOX = colors.HexColor("#FBF7EC")

_fonts_ready = False


def _fonts():
    global _fonts_ready
    if not _fonts_ready:
        pdfmetrics.registerFont(TTFont("DV", os.path.join(ASSETS, "DejaVuSans.ttf")))
        pdfmetrics.registerFont(TTFont("DV-B", os.path.join(ASSETS, "DejaVuSans-Bold.ttf")))
        _fonts_ready = True


MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]


def _date(d):
    return "%d %s %d г." % (d.day, MONTHS[d.month - 1], d.year)


def _money(n):
    s = "{:,.2f}".format(float(n or 0)).replace(",", " ").replace(".", ",")
    return s + " TJS"


def _esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def doc_number(order_id):
    return "№ %s-W" % str(order_id or "")[-6:].upper()


PERIODS = {1: ("1 (один) месяц", "1 месяц"), 3: ("3 (три) месяца", "3 месяца"),
           6: ("6 (шесть) месяцев", "6 месяцев"), 12: ("1 (один) год", "1 год")}


def period_label(months):
    """(фраза для талона, короткая подпись для кнопок и подписи в Telegram)."""
    return PERIODS.get(int(months or 12), PERIODS[12])


def build(order, contacts, created_at=None, months=12):
    """order: {id, clientName, clientPhone, items:[{name, qty, price}], total}; contacts: [строки].

    Возвращает bytes PDF.
    """
    _fonts()
    ink = ParagraphStyle("ink", fontName="DV", fontSize=9.5, leading=13, textColor=INK)
    small = ParagraphStyle("small", parent=ink, fontSize=8, leading=10, textColor=MUTED)
    label = ParagraphStyle("label", parent=ink, fontSize=7.5, leading=9, textColor=MUTED, spaceAfter=2)
    value = ParagraphStyle("value", parent=ink, fontName="DV-B", fontSize=10.5, leading=13)
    title = ParagraphStyle("title", parent=ink, fontName="DV-B", fontSize=20, leading=24, alignment=TA_CENTER, textColor=INK)
    sub = ParagraphStyle("sub", parent=ink, fontSize=9.5, leading=13, alignment=TA_CENTER, textColor=MUTED)
    section = ParagraphStyle("section", parent=ink, fontName="DV-B", fontSize=9, leading=12, textColor=MUTED, spaceBefore=10, spaceAfter=6)
    terms = ParagraphStyle("terms", parent=ink, fontSize=9, leading=13, textColor=INK)
    cell = ParagraphStyle("cell", parent=ink, fontSize=9, leading=12)
    cell_r = ParagraphStyle("cell_r", parent=cell, alignment=TA_RIGHT)
    cell_c = ParagraphStyle("cell_c", parent=cell, alignment=TA_CENTER)
    head_s = ParagraphStyle("head", parent=cell, fontName="DV-B", textColor=MUTED)

    created = created_at or datetime.now()
    buf = BytesIO()
    W, H = A4
    margin = 16 * mm

    def on_page(canv, _doc):
        canv.saveState()
        # верхняя золотая полоса
        canv.setFillColor(GOLD)
        canv.rect(0, H - 4 * mm, W, 4 * mm, stroke=0, fill=1)
        # водяной знак — печать в центре, очень бледно
        wm = os.path.join(ASSETS, "seal_watermark.png")
        if os.path.exists(wm):
            canv.drawImage(wm, W / 2 - 60 * mm, H / 2 - 40 * mm, width=120 * mm, height=80 * mm, mask="auto")
        # рамка
        canv.setStrokeColor(LINE)
        canv.setLineWidth(0.8)
        canv.rect(8 * mm, 8 * mm, W - 16 * mm, H - 16 * mm, stroke=1, fill=0)
        canv.restoreState()

    story = []
    # шапка: логотип слева, номер и дата справа
    logo_path = os.path.join(ASSETS, "logo.png")
    logo = Image(logo_path, width=34 * mm, height=34 * mm * 418 / 420) if os.path.exists(logo_path) else Paragraph("KORVON.SHOP", value)
    tag = Paragraph("Техника · Гаджеты · Аксессуары", small)
    left = [logo, Spacer(1, 2), tag]
    right = [Paragraph('<font name="DV-B" size="12">%s</font>' % _esc(doc_number(order.get("id"))), ParagraphStyle("n", parent=ink, alignment=TA_RIGHT)),
             Paragraph("Выдан: %s" % _date(created), ParagraphStyle("d", parent=small, alignment=TA_RIGHT))]
    head = Table([[left, right]], colWidths=[(W - 2 * margin) * 0.55, (W - 2 * margin) * 0.45])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story += [head, Spacer(1, 10 * mm)]

    story.append(Paragraph("ГАРАНТИЙНЫЙ ТАЛОН", title))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph("Гарантийный срок — %s со дня получения товара" % period_label(months)[0], sub))
    story.append(Spacer(1, 6 * mm))

    # три карточки: покупатель, телефон, дата заказа
    def box(lbl, val):
        return [Paragraph(lbl.upper(), label), Paragraph(_esc(val) or "—", value)]
    created_order = order.get("createdAt") or created
    info = Table([[box("Покупатель", order.get("clientName") or "Клиент"),
                   box("Телефон", order.get("clientPhone") or "—"),
                   box("Дата заказа", _date(created_order))]],
                 colWidths=[(W - 2 * margin) / 3.0] * 3)
    info.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), BOX), ("BOX", (0, 0), (-1, -1), 0.5, LINE),
                              ("INNERGRID", (0, 0), (-1, -1), 0.5, LINE), ("TOPPADDING", (0, 0), (-1, -1), 6),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 7), ("LEFTPADDING", (0, 0), (-1, -1), 8)]))
    story += [info, Paragraph("Приобретённые товары", section)]

    rows = [[Paragraph("Наименование", head_s), Paragraph("Кол-во", ParagraphStyle("hc", parent=head_s, alignment=TA_CENTER)),
             Paragraph("Цена", ParagraphStyle("hr", parent=head_s, alignment=TA_RIGHT)), Paragraph("Сумма", ParagraphStyle("hr2", parent=head_s, alignment=TA_RIGHT))]]
    total = 0.0
    for it in order.get("items") or []:
        qty = int(it.get("qty") or 1)
        price = float(it.get("price") or 0)
        total += price * qty
        rows.append([Paragraph(_esc(it.get("name") or "Товар"), cell), Paragraph(str(qty), cell_c),
                     Paragraph(_money(price), cell_r), Paragraph("<b>%s</b>" % _money(price * qty), cell_r)])
    if not order.get("items"):
        rows.append([Paragraph("—", cell), Paragraph("", cell_c), Paragraph("", cell_r), Paragraph("", cell_r)])
    tbl = Table(rows, colWidths=[(W - 2 * margin) * 0.52, (W - 2 * margin) * 0.12, (W - 2 * margin) * 0.16, (W - 2 * margin) * 0.20], repeatRows=1)
    tbl.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, 0), 0.8, GOLD), ("LINEBELOW", (0, 1), (-1, -1), 0.4, LINE),
                             ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story += [tbl, Spacer(1, 4 * mm)]

    summary = Table([[Paragraph("Итого", ParagraphStyle("it", parent=ink, fontName="DV-B")), Paragraph("<b>%s</b>" % _money(order.get("total") or total), ParagraphStyle("iv", parent=ink, fontName="DV-B", alignment=TA_RIGHT, fontSize=11))]],
                    colWidths=[(W - 2 * margin) * 0.8, (W - 2 * margin) * 0.2])
    summary.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story += [summary, Spacer(1, 7 * mm)]

    story.append(Paragraph(
        "Мы уверены в качестве нашей продукции и предоставляем <b>гарантию на %s</b> с момента получения товара. " % period_label(months)[0] +
        "Гарантия распространяется на производственные дефекты при условии соблюдения правил эксплуатации, "
        "целостности заводской комплектации и предъявления настоящего талона.", terms))
    story.append(Spacer(1, 10 * mm))

    # низ: контакты слева, подпись и печать справа
    contact_lines = [Paragraph("<b>KORVON.SHOP</b>", ParagraphStyle("cb", parent=ink, fontSize=10))] + [Paragraph(_esc(c), small) for c in contacts]
    sig_path = os.path.join(ASSETS, "signature.png")
    seal_path = os.path.join(ASSETS, "seal.png")
    sig_img = Image(sig_path, width=42 * mm, height=42 * mm * 724 / 2172) if os.path.exists(sig_path) else Spacer(1, 1)
    seal_img = Image(seal_path, width=34 * mm, height=34 * mm * 1024 / 1536) if os.path.exists(seal_path) else Spacer(1, 1)
    sign_block = [Paragraph("С уважением,", ParagraphStyle("g", parent=ink, alignment=TA_RIGHT)),
                  Paragraph("Директор магазина KORVON.SHOP", ParagraphStyle("dr", parent=small, alignment=TA_RIGHT)),
                  Spacer(1, 2)]
    pics = Table([[sig_img, seal_img]], colWidths=[46 * mm, 38 * mm])
    pics.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                              ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    sign_block += [pics, Paragraph("<b>Идиев Э.Д.</b> · М.П.", ParagraphStyle("cap", parent=small, alignment=TA_RIGHT))]
    bottom = Table([[contact_lines, sign_block]], colWidths=[(W - 2 * margin) * 0.5, (W - 2 * margin) * 0.5])
    bottom.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story += [bottom, Spacer(1, 10 * mm)]
    story.append(Paragraph("Документ сформирован автоматически сайтом KORVON.SHOP — %s" % _esc(doc_number(order.get("id"))),
                           ParagraphStyle("foot", parent=small, alignment=TA_CENTER)))

    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=16 * mm, bottomMargin=14 * mm,
                            title="Гарантийный талон %s" % doc_number(order.get("id")), author="KORVON.SHOP")
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()
