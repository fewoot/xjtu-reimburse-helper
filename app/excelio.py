# -*- coding: utf-8 -*-
"""订单 Excel 导入 / 台账导出。"""
import os
import re
from datetime import datetime

import openpyxl

from db import now

CN_NUM = re.compile(r"[^\d.\-]")


def _money(v):
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = CN_NUM.sub("", str(v).replace("，", ""))
    try:
        return float(s)
    except Exception:
        return 0.0


def _text(v):
    return "" if v is None else str(v).strip()


def _find_header(rows):
    for i, row in enumerate(rows[:10]):
        joined = "".join(_text(c) for c in row)
        if "订单号" in joined and ("商品名称" in joined or "实付金额" in joined):
            return i, [_text(c) for c in row]
    return None, None


def detect_platform(header):
    if "订单提交时间" in header or "商品金额" in header:
        return "淘宝"
    if "订单时间" in header or "支付方式" in header:
        return "京东"
    return "未知"


def read_order_file(path):
    """读淘宝/京东导出的订单表，返回 (platform, rows)。

    关键点：导出是「订单头 + 商品行」的扁平结构，订单号/时间/店铺/实付
    只出现在每个订单的第一行，必须向下填充。
    """
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    ws = wb.worksheets[0]
    raw = [list(r) for r in ws.iter_rows(values_only=True)]
    wb.close()
    if not raw:
        return "未知", []

    hi, header = _find_header(raw)
    if hi is None:
        raise ValueError("没找到表头（需要包含「订单号」「商品名称」）")
    platform = detect_platform(header)
    idx = {name: i for i, name in enumerate(header)}

    def col(*names):
        for n in names:
            if n in idx:
                return idx[n]
        return None

    c_no = col("订单号")
    c_time = col("订单提交时间", "订单时间")
    c_status = col("订单状态")
    c_shop = col("店铺名称")
    c_item = col("商品名称")
    c_link = col("商品链接")
    c_spec = col("型号款式", "商品编号")
    c_qty = col("商品数量", "数量")
    c_unit = col("商品金额")
    c_paid = col("实付金额")
    c_freight = col("运费")
    c_receiver = col("收货人姓名")
    c_addr = col("收货地址")

    orders = []
    cur = None
    for row in raw[hi + 1:]:
        if not row or all(v in (None, "") for v in row):
            continue
        no = _text(row[c_no]) if c_no is not None else ""
        if no:
            cur = {
                "no": no,
                "time": _text(row[c_time]) if c_time is not None else "",
                "status": _text(row[c_status]) if c_status is not None else "",
                "shop": _text(row[c_shop]) if c_shop is not None else "",
                "paid": _money(row[c_paid]) if c_paid is not None else 0.0,
                "freight": _money(row[c_freight]) if c_freight is not None else 0.0,
                "receiver": _text(row[c_receiver]) if c_receiver is not None else "",
                "addr": _text(row[c_addr]) if c_addr is not None else "",
                "lines": [],
            }
            orders.append(cur)
        if cur is None:
            continue
        item = _text(row[c_item]) if c_item is not None else ""
        if not item:
            continue
        qty = _money(row[c_qty]) if c_qty is not None else 1
        qty = qty or 1
        unit = _money(row[c_unit]) if c_unit is not None else 0.0
        line_paid = _money(row[c_paid]) if c_paid is not None else 0.0
        cur["lines"].append({
            "item": item,
            "spec": _text(row[c_spec]) if c_spec is not None else "",
            "link": _text(row[c_link]) if c_link is not None else "",
            "qty": qty,
            "unit": unit,
            "line_paid": line_paid,
        })

    # 金额归位：淘宝的实付是订单级、且已经包含运费，先把运费扣出来再按商品金额分摊
    for o in orders:
        lines = o["lines"]
        if not lines:
            continue
        calc = sum(l["unit"] * l["qty"] for l in lines)
        if o["paid"] <= 0:
            o["paid"] = round(calc, 2)
        if platform == "京东" and all(l["line_paid"] for l in lines) and len(lines) > 1:
            total_line = sum(l["line_paid"] for l in lines)
            if abs(total_line - o["paid"]) > 0.02:
                o["paid"] = round(total_line, 2)
        freight = round(o["freight"], 2)
        if platform == "淘宝" and freight > 0:
            goods = round(o["paid"] - freight, 2)      # 实付里已经含运费，别重复加
        else:
            goods = round(o["paid"], 2)
        if goods < 0:
            goods = 0.0
        remain = goods
        for i, l in enumerate(lines):
            if len(lines) == 1:
                share = remain
            elif calc > 0:
                share = round(goods * (l["unit"] * l["qty"]) / calc, 2)
            else:
                share = round(goods / len(lines), 2)
            if i == len(lines) - 1:
                share = round(remain - sum(x.get("paid", 0) for x in lines[:i]), 2)
            l["paid"] = share
            l["freight"] = freight if i == 0 else 0.0
    return platform, orders


def import_orders(conn, path):
    """导入订单。**同一个订单号下的多个商品合并成一条**，因为商家通常按订单开一张票。"""
    import json as _json
    from datetime import datetime as _dt
    platform, orders = read_order_file(path)
    batch = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    stat = {"platform": platform, "orders": len(orders), "rows": 0, "added": 0,
            "dup": 0, "skipped": 0, "trash_skipped": 0, "batch": batch}
    existing = set(r["order_no"] for r in conn.execute("SELECT DISTINCT order_no FROM order_lines"))
    trashed = set(r["order_no"] for r in conn.execute("SELECT DISTINCT order_no FROM order_trash WHERE order_no<>''"))
    cutoff = ""
    row = conn.execute("SELECT value FROM settings WHERE key='order_cutoff'").fetchone()
    if row:
        cutoff = (row["value"] or "").strip()

    for o in orders:
        ordered_on = (o["time"] or "")[:10]
        if cutoff and ordered_on and ordered_on <= cutoff:
            stat["skipped"] += 1
            continue

        status = o["status"]
        if any(k in status for k in ("关闭", "取消", "退款", "未付款")):
            stat["skipped"] += len(o["lines"])
            continue
        lines = [l for l in o["lines"] if l["paid"] > 0]
        stat["rows"] += len(o["lines"])
        if not lines:
            stat["skipped"] += max(1, len(o["lines"]))
            continue
        if o["no"] in existing:
            stat["dup"] += 1
            continue
        if o["no"] and o["no"] in trashed:
            stat["trash_skipped"] += 1
            continue

        paid = round(sum(l["paid"] for l in lines), 2)
        freight = round(sum(l["freight"] for l in lines), 2)
        qty = round(sum(l["qty"] for l in lines), 3) or 1
        first = lines[0]
        if len(lines) == 1:
            item, spec = first["item"], first["spec"]
        else:
            item = "%s 等 %d 项" % (first["item"], len(lines))
            specs = [l["spec"] for l in lines if l["spec"]]
            uniq = []
            for s in specs:
                if s not in uniq:
                    uniq.append(s)
            spec = " / ".join(uniq[:4]) + ("…" if len(uniq) > 4 else "")
        items_json = _json.dumps([{"item": l["item"], "spec": l["spec"], "qty": l["qty"],
                                   "unit": l["unit"], "paid": l["paid"]} for l in lines],
                                 ensure_ascii=False)
        conn.execute(
            "INSERT INTO order_lines(platform,order_no,order_time,order_status,shop,item,spec,qty,"
            "unit_price,paid,freight,adj,link,receiver,note,state,created_at,items_json,import_batch)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (platform, o["no"], o["time"], status, o["shop"], item, spec, qty,
             round(paid / qty, 2) if qty else first["unit"], paid, freight, 0, first["link"],
             o["receiver"], "", "open", now(), items_json, batch))
        existing.add(o["no"])
        stat["added"] += 1
    conn.commit()
    return stat


# ───────────────────────── 导出 ─────────────────────────

LEDGER_HEADER = ["序号", "项目", "购买日期", "单价", "数量", "总价（实付）", "运费", "补差价",
                 "差额（发票−实付）", "发票号码", "购买人", "所在位置", "品牌", "型号", "链接",
                 "备注", "订单号", "状态"]


def export_ledger(conn, path, batch_id=None):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "台账"
    ws.append(LEDGER_HEADER)

    sql = ("SELECT l.*, i.no AS inv_no, i.total AS inv_total, i.batch_id AS inv_batch "
           "FROM order_lines l LEFT JOIN invoices i ON i.id=l.invoice_id ")
    args = ()
    if batch_id:
        sql += "WHERE i.batch_id=? "
        args = (batch_id,)
    sql += "ORDER BY l.id"
    rows = conn.execute(sql, args).fetchall()

    total_pay = total_inv = 0.0
    for n, r in enumerate(rows, 1):
        pay = (r["paid"] or 0) + (r["freight"] or 0) + (r["adj"] or 0) + (r["tax_diff"] or 0)
        inv = r["inv_total"] or 0
        total_pay += pay
        total_inv += inv
        ws.append([n, r["item"], (r["order_time"] or "")[:10], r["unit_price"], r["qty"], round(pay, 2),
                   r["freight"] or 0, r["adj"] or 0, round(inv - pay, 2) if inv else "",
                   r["inv_no"] or "", "", "", r["shop"], r["spec"], r["link"], r["note"],
                   r["order_no"], r["state"]])

    ws.append([])
    ws.append(["", "合计", "", "", "", round(total_pay, 2), "", "", round(total_inv - total_pay, 2),
               "", "", "", "", "", "", "", "", ""])
    widths = [6, 46, 12, 9, 7, 11, 8, 9, 13, 22, 9, 10, 18, 18, 30, 20, 20, 9]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    ws.freeze_panes = "C2"
    wb.save(path)
    return len(rows)


def export_missing(conn, path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "缺票清单"
    ws.append(["平台", "订单号", "下单时间", "店铺", "商品", "规格", "数量", "实付", "链接"])
    rows = conn.execute(
        "SELECT * FROM order_lines WHERE state IN ('open','partial') ORDER BY shop, id").fetchall()
    for r in rows:
        ws.append([r["platform"], r["order_no"], (r["order_time"] or "")[:10], r["shop"], r["item"],
                   r["spec"], r["qty"], r["paid"], r["link"]])
    for i, w in enumerate([8, 22, 12, 20, 40, 20, 7, 10, 34], 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    wb.save(path)
    return len(rows)


def export_batch(conn, path, batch_id):
    b = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "报销明细"
    ws.append(["批次", b["id"] if b else batch_id])
    ws.append(["经费卡", b["acct"] if b else ""])
    ws.append(["备注", b["note"] if b else ""])
    ws.append([])
    ws.append(["序号", "开票日期", "发票号码", "销售方", "项目", "数量", "金额", "税额", "价税合计", "流程"])
    rows = conn.execute("SELECT * FROM invoices WHERE batch_id=? ORDER BY id", (batch_id,)).fetchall()
    for n, r in enumerate(rows, 1):
        ws.append([n, r["date"], r["no"], r["seller"], r["item"], r["qty"], r["amount"], r["tax"],
                   r["total"], r["flow"]])
    ws.append([])
    ws.append(["", "合计", "", "", "", "", "", "", round(sum((r["total"] or 0) for r in rows), 2), ""])
    for i, w in enumerate([6, 12, 24, 30, 36, 7, 10, 9, 11, 9], 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    wb.save(path)
    return len(rows)



