# -*- coding: utf-8 -*-
"""数电票 / 电子发票 PDF 解析。

做法：取 PDF 的文字与坐标，按 y 聚成行、按 x 分列。
不依赖固定坐标，靠表头"项目名称/数量/单价/金额/税额"的位置推断列边界。
"""
import re
import os

try:
    import fitz  # PyMuPDF
except Exception:  # pragma: no cover
    fitz = None


class InvoiceParseError(Exception):
    pass


HEADER_LABELS = ["项目名称", "规格型号", "单位", "数量", "单价", "金额", "税率", "税额"]


def _header_columns(row):
    """把表头行摊成"逐字符 + x 坐标"，再用已知列名去匹配，避免把「金额」和「税率」粘在一起。"""
    chars = []
    for (x0, x1, t) in row["items"]:
        n = max(len(t), 1)
        for k, ch in enumerate(t):
            chars.append((ch, x0 + (x1 - x0) * (k + 0.5) / n))
    s = "".join(c for c, _ in chars)
    cols = {}
    for name in HEADER_LABELS:
        i = s.find(name)
        if i < 0:
            continue
        xs = [chars[j][1] for j in range(i, i + len(name))]
        cols["税率/征收率" if name == "税率" else name] = sum(xs) / len(xs)
    return cols


def _find_columns(rows):
    for r in rows:
        texts = "".join(t[2] for t in r["items"])
        if "项目名称" in texts and ("金额" in texts or "数量" in texts):
            cols = _header_columns(r)
            if "项目名称" in cols and ("金额" in cols or "单价" in cols):
                return cols, r["y"]
    return None, None


def _lines(words, tol=3.0):
    """把 words 按 y 聚成行，返回 [{y, items:[(x0,x1,text)]}]"""
    rows = []
    for w in sorted(words, key=lambda w: (round(w[1], 1), w[0])):
        x0, y0, x1, y1, text = w[0], w[1], w[2], w[3], w[4]
        placed = False
        for r in rows:
            if abs(r["y"] - y0) <= tol:
                r["items"].append((x0, x1, text))
                placed = True
                break
        if not placed:
            rows.append({"y": y0, "items": [(x0, x1, text)]})
    for r in rows:
        r["items"].sort(key=lambda t: t[0])
    return rows


def _num(s):
    s = (s or "").strip().replace("¥", "").replace("￥", "").replace(",", "").replace(" ", "")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group()) if m else None


def _assign(x_center, cols):
    """按最近列中心归类。"""
    best, bestd = None, 1e9
    for name, cx in cols.items():
        d = abs(x_center - cx)
        if d < bestd:
            best, bestd = name, d
    return best


NAME_KEYS = ("购", "销", "买", "售", "方", "信", "息")


def _split_sides(words, page_w):
    """购买方在左、销售方在右。

    名称那一行经常和标签差几个像素（有的在标签上方），所以按纵向 ±9 的小窗口找值，
    不再依赖"同一行"。
    """
    mid = page_w * 0.45
    toks = [{"x0": w[0], "x1": w[2], "y": (w[1] + w[3]) / 2.0, "t": w[4]} for w in words]
    buyer = {"name": "", "tax": ""}
    seller = {"name": "", "tax": ""}

    def is_name_label(i):
        t = toks[i]
        if t["t"].startswith("名称"):
            return True
        if t["t"] == "名" and i + 1 < len(toks):
            u = toks[i + 1]
            if u["t"].startswith("称") and abs(u["y"] - t["y"]) < 6 and (u["x0"] - t["x1"]) < 24:
                return True
        return False

    for i, t in enumerate(toks):
        if not is_name_label(i):
            continue
        side = "buyer" if t["x0"] < mid else "seller"
        limit = mid if side == "buyer" else page_w
        # 「名」+「称：」被拆成两个词的版式：把「称」这个词跳过去
        skip_idx = set()
        if t["t"] == "名" and i + 1 < len(toks) and toks[i + 1]["t"].startswith("称"):
            skip_idx.add(i + 1)
        vals = []
        last_x = t["x1"]
        for j in sorted(range(len(toks)), key=lambda k: toks[k]["x0"]):
            u = toks[j]
            if j == i or j in skip_idx:
                continue
            if abs(u["y"] - t["y"]) > 9:
                continue
            if u["x0"] <= t["x0"] + 1:
                continue
            if u["x0"] > limit:
                break
            if u["x0"] - last_x > 60:
                break
            if u["t"] in NAME_KEYS or "统一社会信用" in u["t"] or is_name_label(j):
                break
            vals.append(u["t"])
            last_x = u["x1"]
        name = "".join(vals).strip()
        slot = buyer if side == "buyer" else seller
        if name and not slot["name"]:
            slot["name"] = name

    for t in toks:
        if not re.fullmatch(r"[0-9A-Z]{15,20}", t["t"].strip()):
            continue
        slot = buyer if t["x0"] < mid else seller
        if not slot["tax"]:
            slot["tax"] = t["t"].strip()

    return buyer, seller


def calc_flow(total, qty, settings=None):
    """按学校规则判断要不要走特殊流程。"""
    total = total or 0
    qty = qty or 1
    unit = total / qty if qty else total
    if unit >= 1000 or (500 <= unit < 1000 and qty > 20):
        return "固定审批"
    if total >= 500:
        return "低耐值"
    return "普通"


def parse_invoice_pdf(path):
    if fitz is None:
        raise InvoiceParseError("没装 PyMuPDF，无法解析 PDF")
    if not os.path.exists(path):
        raise InvoiceParseError("文件不存在：%s" % path)

    doc = fitz.open(path)
    if doc.page_count == 0:
        raise InvoiceParseError("空 PDF")

    pages = []
    text_all = ""
    for pno in range(doc.page_count):
        pg = doc[pno]
        t = pg.get_text("text") or ""
        text_all += t + "\n"
        words = pg.get_text("words")
        pages.append({"text": t, "words": words, "w": pg.rect.width, "rows": _lines(words)})

    if len(text_all.strip()) < 20:
        raise InvoiceParseError("没有文字层（可能是扫描件/照片），需要人工录入")

    # 表头以第一张有表格的页为准；多页发票每页都会重复表头
    cols, header_y = None, None
    for p in pages:
        c, hy = _find_columns(p["rows"])
        if c:
            cols, header_y = c, hy
            break

    # ── 商品行：跨页累加 ──
    item_texts, amounts, taxes, qtys, prices = [], [], [], [], []
    for p in pages:
        rows = p["rows"]
        page_cols, page_header_y = _find_columns(rows)
        use_cols = page_cols or cols
        if not use_cols:
            continue
        begin = (page_header_y + 6) if page_header_y is not None else 0
        for r in rows:
            if r["y"] <= begin:
                continue
            joined = "".join(t[2] for t in r["items"]).replace(" ", "")
            # 合计/小计/价税合计这类汇总行，以及带 ¥ 的行都不算商品
            if any(k in joined for k in ("合计", "小计", "价税合计", "项目名称", "税率/征收率")):
                continue
            if any(t[2].startswith("¥") or t[2].startswith("￥") for t in r["items"]):
                continue
            buckets = {}
            for (x0, x1, t) in r["items"]:
                c = _assign((x0 + x1) / 2, use_cols)
                buckets.setdefault(c, []).append(t)
            if not (buckets.get("金额") or buckets.get("税额")):
                continue
            if buckets.get("项目名称"):
                item_texts.append("".join(buckets["项目名称"]))
            if buckets.get("金额"):
                v = _num("".join(buckets["金额"]))
                if v is not None:
                    amounts.append(v)
            if buckets.get("税额"):
                v = _num("".join(buckets["税额"]))
                if v is not None:
                    taxes.append(v)
            if buckets.get("数量"):
                v = _num("".join(buckets["数量"]))
                if v is not None:
                    qtys.append(v)
            if buckets.get("单价"):
                v = _num("".join(buckets["单价"]))
                if v is not None:
                    prices.append(v)

    amount_sum = round(sum(amounts), 2)
    tax_sum = round(sum(taxes), 2)
    qty = round(sum(qtys), 4) if qtys else 1
    calc_total = round(amount_sum + tax_sum, 2)

    # ── 价税合计：在所有页里找 ¥ 金额，和明细合计对得上就用它 ──
    money_tokens = []
    for p in pages:
        for r in p["rows"]:
            for (x0, x1, t) in r["items"]:
                if t.startswith("¥") or t.startswith("￥"):
                    v = _num(t)
                    if v is not None:
                        money_tokens.append(v)
    total = None
    if calc_total > 0:
        for v in money_tokens:
            if abs(v - calc_total) < 0.02:
                total = calc_total
                break
    if total is None and money_tokens:
        # 明细没加对（比如少了一页），退而取票面上最大的金额
        big = max(money_tokens)
        total = big if not calc_total or abs(big - calc_total) > 0.02 else calc_total
    if total is None:
        total = calc_total

    # ── 号码 / 日期 / 订单号 ──
    inv_no = ""
    m = re.search(r"(?<!\d)(\d{20})(?!\d)", text_all)
    if m:
        inv_no = m.group(1)
    if not inv_no:
        m = re.search(r"发票号码[::]?\s*([0-9]{8,20})", text_all)
        if m:
            inv_no = m.group(1)

    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text_all)
    date = "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3))) if m else ""

    m = re.search(r"订单号[::]?\s*([0-9]{8,20})", text_all)
    order_hint = m.group(1) if m else ""

    buyer, seller = _split_sides(pages[0]["words"], pages[0]["w"])

    names = []
    for t in item_texts:
        t = (t or "").strip()
        if t and t not in names:
            names.append(t)
    if not names:
        item_text = ""
    elif len(names) == 1:
        item_text = names[0][:120]
    else:
        item_text = ("%s 等 %d 项" % (names[0][:40], len(names)))[:120]

    result = {
        "no": inv_no,
        "date": date,
        "buyer": buyer["name"],
        "buyer_tax": buyer["tax"],
        "seller": seller["name"],
        "seller_tax": seller["tax"],
        "item": item_text,
        "qty": qty,
        "amount": amount_sum,
        "tax": tax_sum,
        "total": round(total, 2),
        "order_no_hint": order_hint,
        "text_head": text_all[:400],
        "pages": doc.page_count,
    }
    result["flow"] = calc_flow(result["total"], result["qty"])
    doc.close()

    if not result["no"]:
        raise InvoiceParseError("没识别出发票号码")
    if not result["total"]:
        raise InvoiceParseError("没识别出价税合计")
    return result
