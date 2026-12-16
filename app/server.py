# -*- coding: utf-8 -*-
"""西交报销助手 · 本地服务（只用标准库 http.server）"""
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db
import excelio
import parser as invoice_parser
import update as update_mod


def _setting(conn, key, default=""):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def _set_setting(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))

APP_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(APP_DIR, "static")
PORT = int(os.environ.get("REIMB_PORT", "8765"))

# 页面还活着的证据：心跳 + 「要走了」的倒计时
_LOCK = threading.Lock()
LAST_BEAT = {"t": None}
BYE_AT = {"t": None}
# 用 monotonic 计时：电脑睡眠的时间不算进去，醒来不会误判成「页面没了」
BEAT_TIMEOUT = int(os.environ.get("REIMB_BEAT_TIMEOUT", "1800"))  # 秒；浏览器后台会降频甚至冻结，留足余量
BYE_DELAY = int(os.environ.get("REIMB_BYE_DELAY", "10"))          # 关页面后等这么久，给刷新留时间


def watchdog(srv):
    last_beat = None
    while True:
        time.sleep(2)
        now = time.monotonic()
        with _LOCK:
            bye = BYE_AT["t"]
            beat = LAST_BEAT["t"]
        if beat != last_beat:
            last_beat = beat
        if bye and now >= bye:
            print("页面已关闭，程序自动退出。")
            srv.shutdown()
            return
        if beat and now - beat > BEAT_TIMEOUT:
            print("页面已经 %d 分钟没响应，程序自动退出。" % (BEAT_TIMEOUT // 60))
            srv.shutdown()
            return

MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg",
        ".svg": "image/svg+xml", ".ico": "image/x-icon", ".pdf": "application/pdf"}


def _safe_name(name, default="file"):
    name = os.path.basename(name or default)
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
    return name or default


def _uniq_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 1
    while True:
        p = "%s(%d)%s" % (base, i, ext)
        if not os.path.exists(p):
            return p
        i += 1


def move_file(src, dst_dir, conn=None, record=None, newname=None):
    """复制 → 校验大小 → 删源，返回新路径。newname 可以顺便改名。"""
    os.makedirs(dst_dir, exist_ok=True)
    dst = _uniq_path(os.path.join(dst_dir, _safe_name(newname or os.path.basename(src))))
    shutil.copy2(src, dst)
    if os.path.getsize(src) != os.path.getsize(dst):
        raise IOError("复制后大小不一致：%s" % src)
    if os.path.abspath(src) != os.path.abspath(dst):
        os.remove(src)
    if record is not None:
        record.append([src, dst])
    return dst


def short_name(name, limit=6):
    """商家名字取个简称：去掉公司/店这类后缀，太长就截断。"""
    s = (name or "").strip()
    for suf in ("股份有限公司", "有限责任公司", "有限公司", "旗舰店", "专营店", "专卖店",
                "工厂店", "公司", "店铺", "店"):
        if s.endswith(suf) and len(s) > len(suf):
            s = s[:-len(suf)]
            break
    s = s.strip(" （）()·-—")
    if not s:
        s = "发票"
    return s[:limit]


def invoice_file_name(info):
    """发票文件名：商家简称_价税合计.pdf"""
    amt = "%.2f" % (info.get("total") or 0)
    return "%s_%s.pdf" % (short_name(info.get("seller")), amt)


def invoice_label(item, seller=""):
    """发票里的物品名：*电子元件*压电陶瓷蜂鸣 → 压电陶瓷蜂鸣。"""
    s = (item or "").strip()
    if "*" in s:
        parts = [p for p in s.split("*") if p.strip()]
        s = parts[-1] if parts else s
    s = re.sub(r"\s*等\s*\d+\s*(项|件)\s*$", "", s).strip()
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "", s).strip()
    if not s:
        s = short_name(seller)
    return s[:14]


def amount_text(v):
    """345.30 → 345.3；330.00 → 330。"""
    s = ("%.2f" % (v or 0)).rstrip("0").rstrip(".")
    return s or "0"


MATERIAL_RULES = {
    "approval_low": (["低值耐用品", "入库/出库登记单", "入库登记单", "记账单编号"], "低耐值审批表（材料入库登记单）"),
    "approval_high": (["高值材料审批表"], "高值材料审批表"),
    "fixed_sheet": (["固定资产建账报销凭证", "固定资产", "报销凭证"], "固定资产集成报销单"),
    "asset": (["西安交通大学报销单", "预约单号"], "报销单"),
    "invoice_audit": (["发票", "审核"], "官方发票审核单"),
    "contract": (["合同"], "采购合同"),
}


def validate_material(path, key):
    """粗略看一眼上传的文件像不像它该是的东西。只提示，不拦。"""
    rules = MATERIAL_RULES.get(key)
    if not rules:
        return True, ""
    words, name = rules
    if path.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp")):
        return True, "图片没法核对内容，记得自己看一眼是不是对的那张。"
    try:
        import fitz
        doc = fitz.open(path)
        text = ""
        for i in range(min(doc.page_count, 2)):
            text += doc[i].get_text("text")
        doc.close()
    except Exception:
        return True, ""
    if len(text.strip()) < 10:
        return True, "这个文件读不出文字（可能是扫描件），没法帮你核对，记得自己看一眼。"
    if any(w in text for w in words):
        return True, ""
    return False, "看着不太像「%s」，你确认一下是不是传错了？" % name


def build_checks(rows, inv_total, category=""):
    """按学校的材料报销流程（思维导图）生成本批要交的材料清单。"""
    checks = []
    units = []
    for r in rows:
        qty = r["qty"] or 1
        total = r["total"] or 0
        units.append((total / qty, qty, total))
    is_asset_std = any(u >= 1000 or (500 <= u < 1000 and q > 20) for u, q, _ in units)
    is_low = any(t >= 500 for _, _, t in units)

    if is_asset_std:
        if category == "material":
            checks += [
                {"key": "approval_low", "label": "低耐值审批表（材料入库登记单）",
                 "hint": "高值材料也要先办低值耐用品入库"},
                {"key": "approval_high", "label": "高值材料审批表",
                 "hint": "达到固定资产金额但属于材料，必须走高值材料审批；两张表都要交"},
            ]
        else:
            if inv_total >= 50000:
                checks.append({"key": "contract", "label": "采购合同",
                               "hint": "单批 ≥ 5 万元，要合同"})
            checks += [
                {"key": "asset_pic", "label": "资产图片", "hint": "设备照片，固定资产建账要用"},
                {"key": "fixed_sheet", "label": "固定资产审核 + 报销集成单据",
                 "hint": "资产处出具的集成单据，缺了财务不收；这份单据已经包含报销单，后面不用再传"},
            ]
    elif is_low:
        checks.append({"key": "approval_low", "label": "低耐值审批表（材料入库登记单）",
                       "hint": "走了低耐值就必须交这张表；如果达到高值标准，还要再加一张高值材料审批表"})

    if inv_total >= 10000:
        checks.append({"key": "invoice_audit", "label": "官方发票审核单",
                       "hint": "单批 ≥ 1 万元（或发票没过学校系统），要官方审核单", "stage": "submit"})
    return checks


def invoice_order_ids(conn, inv_id):
    """这张发票核对了哪些订单（可能多个）。"""
    rows = conn.execute("SELECT order_line_id FROM invoice_orders WHERE invoice_id=? ORDER BY order_line_id",
                        (inv_id,)).fetchall()
    ids = [r["order_line_id"] for r in rows if r["order_line_id"]]
    if not ids:
        inv = conn.execute("SELECT order_line_id FROM invoices WHERE id=?", (inv_id,)).fetchone()
        if inv and inv["order_line_id"]:
            ids = [inv["order_line_id"]]
    return ids


def _attach_multi_info(conn, d):
    """一张票对了多张订单时，把订单号和合计实付换成合计值。"""
    try:
        ids = invoice_order_ids(conn, d["id"])
    except Exception:
        return d
    if len(ids) > 1:
        ph = ",".join("?" * len(ids))
        rows = conn.execute("SELECT * FROM order_lines WHERE id IN (%s) ORDER BY id" % ph, ids).fetchall()
        if rows:
            d["order_multi"] = len(ids)
            nos = [(r["order_no"] or ("手动%s" % r["id"])) for r in rows]
            d["order_no"] = nos[0] + (" 等 %d 单" % len(rows) if len(rows) > 1 else "")
            d["order_pay"] = round(sum(line_pay(r) for r in rows), 2)
            d["order_shop"] = rows[0]["shop"]
            d["order_item"] = "%s 等 %d 单" % (rows[0]["item"], len(rows))
    return d


def link_multi(conn, inv_id, line_ids, reason="", kind="manual"):
    """一张发票对多个订单：多张订单金额之和应该和发票差不多。"""
    inv = conn.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
    if not inv:
        raise ValueError("发票不存在")
    lines = []
    for lid in line_ids:
        l = conn.execute("SELECT * FROM order_lines WHERE id=?", (int(lid),)).fetchone()
        if l:
            lines.append(l)
    if not lines:
        raise ValueError("没选订单")
    conn.execute("DELETE FROM invoice_orders WHERE invoice_id=?", (inv_id,))
    for l in lines:
        conn.execute("INSERT OR IGNORE INTO invoice_orders(invoice_id, order_line_id) VALUES(?,?)",
                     (inv_id, l["id"]))
    conn.execute("UPDATE invoices SET state='matched', order_line_id=?, match_reason=?, match_type=?"
                 " WHERE id=?", (lines[0]["id"], reason, kind, inv_id))
    for l in lines:
        conn.execute("UPDATE order_lines SET state='invoiced', invoice_id=? WHERE id=?", (inv_id, l["id"]))
    db.log_event(conn, "match_multi", {"invoice": inv["no"], "orders": [l["order_no"] for l in lines]})
    conn.commit()


def _recompute_line_states(conn, ids):
    for lid in ids:
        line = conn.execute("SELECT * FROM order_lines WHERE id=?", (lid,)).fetchone()
        if not line:
            continue
        done = invoiced_sum(conn, lid)
        if done >= line_match_amount(line) - 0.05:
            st = "invoiced"
        elif done > 0.05:
            st = "partial"
        else:
            st = "open"
        last = conn.execute("SELECT id FROM invoices WHERE order_line_id=? ORDER BY id DESC LIMIT 1",
                            (lid,)).fetchone()
        conn.execute("UPDATE order_lines SET state=?, invoice_id=? WHERE id=?",
                     (st, last["id"] if last else None, lid))


def _unlink_invoice_orders(conn, inv_id, ids=None):
    """删发票/退回时，把关联的订单重新算状态。"""
    if ids is None:
        ids = invoice_order_ids(conn, inv_id)
    conn.execute("DELETE FROM invoice_orders WHERE invoice_id=?", (inv_id,))
    _recompute_line_states(conn, ids)
    return ids


def _log_update(msg):
    """更新检查/下载的日志，方便排查连不上 GitHub 的原因。"""
    try:
        os.makedirs(db.DIRS["logs"], exist_ok=True)
        p = os.path.join(db.DIRS["logs"], "更新.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


ORDER_TRASH_COLS = ("platform", "order_no", "order_time", "order_status", "shop", "item",
                    "spec", "qty", "unit_price", "paid", "freight", "adj", "link", "receiver",
                    "note", "invoice_amount", "tax_diff", "items_json", "import_batch", "created_at")


def trash_order(conn, oid):
    """把订单挪进订单回收站（保留全部字段，可退回）。"""
    row = conn.execute("SELECT * FROM order_lines WHERE id=?", (oid,)).fetchone()
    if not row:
        return None
    vals = [row[c] for c in ORDER_TRASH_COLS]
    conn.execute("INSERT INTO order_trash(%s, deleted_at) VALUES(%s, ?)" % (
        ", ".join(ORDER_TRASH_COLS), ", ".join("?" * len(ORDER_TRASH_COLS))), vals + [
        datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    conn.execute("DELETE FROM order_lines WHERE id=?", (oid,))
    return row


def _order_total(o):
    return round((o["paid"] or 0) + (o["freight"] or 0) + (o["adj"] or 0), 2)


def _order_key(o):
    no = (o["order_no"] or "").strip()
    return no if no else "id:%d" % o["id"]


def _invoice_has_valid_order(conn, inv, valid_ids):
    try:
        for lid in invoice_order_ids(conn, inv["id"]):
            if lid in valid_ids:
                return True
    except Exception:
        pass
    return False


def reconcile_scan(conn):
    """待开票订单 vs 已用发票（已匹配/已入批），金额完全一致的列出来。"""
    orders = conn.execute("SELECT * FROM order_lines WHERE state IN ('open','partial') ORDER BY id DESC").fetchall()
    invs = conn.execute(
        "SELECT i.*, b.status AS b_status, b.date AS b_date FROM invoices i "
        "LEFT JOIN batches b ON b.id = i.batch_id "
        "WHERE i.state IN ('matched','batched') ORDER BY i.id DESC").fetchall()
    valid = {r["id"] for r in conn.execute("SELECT id FROM order_lines")}
    decided = {(r["order_key"], r["invoice_no"]) for r in
               conn.execute("SELECT order_key, invoice_no FROM reconcile_decisions")}
    orphans = [i for i in invs if not _invoice_has_valid_order(conn, i, valid)]
    by_total = {}
    for i in orphans:
        by_total.setdefault(round(i["total"] or 0, 2), []).append(i)
    items = []
    for o in orders:
        key = _order_key(o)
        total = _order_total(o)
        for i in by_total.get(total, []):
            if (key, i["no"]) in decided:
                continue
            items.append({"order": dict(o), "invoice": dict(i), "order_key": key})
    decisions = [dict(r) for r in conn.execute("SELECT * FROM reconcile_decisions ORDER BY id DESC")]
    return {"ok": True, "items": items, "decisions": decisions,
            "counts": {"open_orders": len(orders), "used_invoices": len(invs),
                       "orphans": len(orphans), "candidates": len(items),
                       "decided": len(decisions)}}


def cleanup_old_orders(conn, cutoff):
    """把待开票里日期 <= cutoff 的旧订单删掉（已配票/已进批次的不动）。"""
    cutoff = (cutoff or "").strip()
    if not cutoff:
        return 0
    rows = conn.execute(
        "SELECT id FROM order_lines WHERE state='open' AND invoice_id IS NULL AND batch_id IS NULL"
        " AND order_time<>'' AND substr(order_time,1,10) <= ?", (cutoff,)).fetchall()
    for r in rows:
        conn.execute("DELETE FROM order_lines WHERE id=?", (r["id"],))
    conn.commit()
    return len(rows)


def _move_to_unreimb(conn, inv):
    """把不报的发票挪到 06_无法报销，路径跟着更新。"""
    if inv["file_path"] and os.path.isfile(inv["file_path"]):
        month = (inv["date"] or "")[:7] or "未分类"
        try:
            p = move_file(inv["file_path"], os.path.join(db.DIRS["unreimb"], month))
            conn.execute("UPDATE invoices SET file_path=? WHERE id=?", (p, inv["id"]))
        except Exception:
            pass


def invoiced_sum(conn, line_id):
    """这一行订单已经开过多少发票（可能一单多票）。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(total),0) s FROM invoices WHERE order_line_id=? AND state IN ('matched','batched')",
        (line_id,)).fetchone()
    return round(row["s"], 2)


def line_pay(line):
    """实际支出 = 平台实付 + 运费 + 补差 + 为多开发票另付的税差。"""
    try:
        diff = line["tax_diff"] or 0
    except (KeyError, IndexError):
        diff = 0
    return round((line["paid"] or 0) + (line["freight"] or 0) + (line["adj"] or 0) + diff, 2)


def line_match_amount(line):
    """和发票对金额时用哪个数：优先你填的「发票款项」，没填就用实付。"""
    try:
        v = line["invoice_amount"]
    except (KeyError, IndexError):
        v = None
    if v and v > 0:
        return round(v, 2)
    return line_pay(line)


def suggest_match(conn, inv):
    """给发票找订单行，返回 (order_line_id, 原因, 是否高置信)。

    支持「一单多票」：只看还没开满的订单行，比的是"还差多少"。
    """
    total = inv["total"] or 0
    rows = conn.execute("SELECT * FROM order_lines WHERE state IN ('open','partial')").fetchall()
    cands = []
    for r in rows:
        done = invoiced_sum(conn, r["id"])
        remain = round(line_match_amount(r) - done, 2)
        if remain > 0.05:
            cands.append((r, remain, done))

    if inv["order_no_hint"]:
        hit = [(r, rem, d) for r, rem, d in cands if r["order_no"] == inv["order_no_hint"]]
        if hit:
            hit.sort(key=lambda x: abs(x[1] - total))
            return hit[0][0]["id"], "发票备注里写着订单号", True

    # 1) 先看你填的「发票款项」（还没开过票的才算数，避免重复挂）
    for r, rem, done in cands:
        if r["invoice_amount"] and done <= 0.05 and abs((r["invoice_amount"] or 0) - total) <= 0.05:
            return r["id"], "对上了你填的发票款项", True

    seller = (inv["seller"] or "").strip()
    same = []
    if seller:
        for r, rem, done in cands:
            shop = (r["shop"] or "").strip()
            if shop and (shop in seller or seller in shop or shop[:4] == seller[:4]):
                same.append((r, rem, done))
    for r, rem, done in same:
        if abs(rem - total) <= 0.05:
            return r["id"], "销售方和金额都对得上" + ("（补开剩余）" if done > 0.05 else ""), True
    for r, rem, done in same:
        if total <= rem + 0.05:
            return r["id"], "商家一致，发票金额 ≥ 还差 %.2f" % rem, False

    # 2) 没填发票款项的（或没对上），退回到按实付金额找；
    #    只对「还没开过票」的订单生效，否则容易把别家的票挂到已开了一部分的单上
    for r, rem, done in cands:
        if done > 0.05:
            continue
        if abs(line_pay(r) - total) <= 0.05:
            return r["id"], "按实付金额对得上", False

    for r, rem, done in cands:
        if done > 0.05:
            continue
        if abs(rem - total) <= 0.05:
            return r["id"], "只有金额一致", False
    return None, "", False


def auto_match(conn, inv):
    line_id, reason, high = suggest_match(conn, inv)
    return (line_id, reason) if high else (None, reason)


def link_invoice(conn, inv_id, line_id, reason="", kind="auto"):
    inv = conn.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
    line = conn.execute("SELECT * FROM order_lines WHERE id=?", (line_id,)).fetchone()
    if not inv or not line:
        raise ValueError("发票或订单行不存在")
    # 文件挪到「已匹配」子目录
    newp = inv["file_path"]
    if inv["file_path"] and os.path.isfile(inv["file_path"]):
        month = (inv["date"] or "")[:7] or "未分类"
        target = os.path.join(db.DIRS["library_matched"], month)
        if os.path.abspath(os.path.dirname(inv["file_path"])) != os.path.abspath(target):
            try:
                newp = move_file(inv["file_path"], target)
            except Exception:
                newp = inv["file_path"]
    conn.execute("UPDATE invoices SET state='matched', order_line_id=?, match_reason=?, match_type=?,"
                 " file_path=? WHERE id=?", (line_id, reason, kind, newp, inv_id))
    done = invoiced_sum(conn, line_id)
    pay = line_match_amount(line)
    state = "invoiced" if done >= pay - 0.05 else "partial"
    conn.execute("UPDATE order_lines SET invoice_id=?, state=? WHERE id=?", (inv_id, state, line_id))
    db.log_event(conn, "match", {"invoice": inv["no"], "order": line["order_no"],
                                 "reason": reason, "kind": kind, "done": done, "pay": pay})
    conn.commit()


A4_W, A4_H = 595.2756, 841.8898


def _text_major_dir(page):
    """页面文字的主方向（未旋转坐标系）：(1,0) 横排，(0,1) 竖排。"""
    try:
        d = page.get_text("dict")
    except Exception:
        return None
    h = v = 0
    for b in d.get("blocks", []):
        for line in b.get("lines", []):
            dx, dy = line.get("dir", (1, 0))
            if abs(dx) >= abs(dy):
                h += 1
            else:
                v += 1
    if h + v == 0:
        return None
    return (1, 0) if h >= v else (0, 1)


def _add_pdf_page(new, src, pno):
    """把源 PDF 的一页放进合并结果：

    - 文字横着、页面也是竖的 → 原样放
    - 文字横着、页面是宽的（横幅发票）→ 缩放进竖版 A4，不旋转文字（否则字就竖了）
    - 文字本来是竖的（侧扫件）→ 转 90° 让它横过来
    """
    import fitz
    page = src[pno]
    d = _text_major_dir(page)
    rot = page.rotation
    if d is not None:
        dx, dy = d
        if rot % 180 == 90:          # 页面自带旋转，先把方向换算到显示方向
            dx, dy = dy, -dx
        if abs(dy) > abs(dx):        # 显示时是竖的 → 转 -90
            rot = (rot - 90) % 360
        elif rot % 360 == 180:       # 倒着的 → 翻正
            rot = 0
    try:
        page.set_rotation(rot)
    except Exception:
        pass

    r = page.rect
    if r.width > r.height + 1:
        scale = min(A4_W / r.width, A4_H / r.height)
        w, h = r.width * scale, r.height * scale
        x, y = (A4_W - w) / 2, (A4_H - h) / 2
        out = new.new_page(width=A4_W, height=A4_H)
        out.show_pdf_page(fitz.Rect(x, y, x + w, y + h), src, pno, rotate=0)
    else:
        new.insert_pdf(src, from_page=pno, to_page=pno)


def _text_bbox(page):
    """页面上所有文字的外接框 (宽, 高)，判断发票是“宽版”还是“长条版”。"""
    try:
        d = page.get_text("dict")
    except Exception:
        return None
    x0 = y0 = 1e9
    x1 = y1 = -1e9
    for b in d.get("blocks", []):
        r = b.get("bbox")
        if not r:
            continue
        if (r[2] - r[0]) < 2 or (r[3] - r[1]) < 2:
            continue
        x0 = min(x0, r[0]); y0 = min(y0, r[1])
        x1 = max(x1, r[2]); y1 = max(y1, r[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return (x1 - x0, y1 - y0)


_VISUAL_ANNOTS = {"Text", "FreeText", "Line", "Square", "Circle", "Polygon", "PolyLine",
                  "Highlight", "Underline", "Squiggly", "StrikeOut", "Stamp", "Caret",
                  "Ink", "FileAttachment", "Redact"}


def _visible_annots(page):
    try:
        return [a for a in (page.annots() or []) if a.type[1] in _VISUAL_ANNOTS]
    except Exception:
        return []


def _raster_into(new, page, dest, rotate_deg=0):
    """把整页（含注解）渲染成图片贴到 dest：章子、水印、透明层都不会丢。

    rotate_deg 放在渲染矩阵里（不是转页面），照片和注解一起转，不会错位。
    """
    import fitz
    dpi = 360
    try:
        m = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        if rotate_deg:
            m = m.prerotate(rotate_deg)
        pm = page.get_pixmap(matrix=m, annots=True, alpha=False)
        data = pm.tobytes("png")
        if len(data) > 1200000:
            data = pm.tobytes("jpg", jpg_quality=88)
        out = new.new_page(width=A4_W, height=A4_H)
        out.insert_image(dest, stream=data)
        return out
    except Exception:
        return None


def _overlay_annots(out_page, src, pno, dest, scale, rotate270):
    """兜底：show_pdf_page 不会画注解（很多电子发票的红章是 Stamp 注解），把注解区域单独渲染上去。"""
    import fitz
    try:
        page = src[pno]
        W, H = page.rect.width, page.rect.height
        annots = list(page.annots() or [])
    except Exception:
        return
    for a in annots:
        try:
            if a.type[1] not in _VISUAL_ANNOTS:
                continue
            r = a.rect
            if r.is_empty or r.width < 2 or r.height < 2:
                continue
            if rotate270:
                pts = [(r.x0, r.y0), (r.x1, r.y0), (r.x0, r.y1), (r.x1, r.y1)]
                mapped = [(dest.x0 + (H - y) * scale, dest.y0 + x * scale) for x, y in pts]
            else:
                mapped = [(dest.x0 + x * scale, dest.y0 + y * scale)
                          for x, y in ((r.x0, r.y0), (r.x1, r.y0), (r.x0, r.y1), (r.x1, r.y1))]
            xs = [p[0] for p in mapped]
            ys = [p[1] for p in mapped]
            tr = fitz.Rect(min(xs), min(ys), max(xs), max(ys))
            if tr.is_empty:
                continue
            dpi = 300
            # 用整页渲染再裁注解区域：a.get_pixmap() 的透明图直接 insert_image 会让 PyMuPDF 崩溃
            pm = page.get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), clip=r,
                                 annots=True, alpha=False)
            out_page.insert_image(tr, pixmap=pm, rotate=(270 if rotate270 else 0))
        except Exception:
            continue


def _add_invoice_page(new, src, pno):
    """发票页统一处理：

    - 宽版发票（常见数电票）→ 转成竖版、发票头朝右（财务要求的装订方向）
    - 长条/纵向发票 → 保持原样，不旋转
    - 页面带图章/水印注解 → 整页渲染成图片再放（保证章子不丢，最稳）
    """
    import fitz
    page = src[pno]
    try:
        page.set_rotation(0)
    except Exception:
        pass
    dims = _text_bbox(page)
    r = page.rect
    if dims:
        wide = dims[0] > dims[1] * 1.03
    else:
        wide = r.width > r.height + 1
    has_annots = bool(_visible_annots(page))

    if wide:
        sc = min(A4_W * 0.95 / r.height, A4_H * 0.95 / r.width)
        w, h = r.height * sc, r.width * sc
        rect = fitz.Rect((A4_W - w) / 2, (A4_H - h) / 2, (A4_W + w) / 2, (A4_H + h) / 2)
        if has_annots:
            out = _raster_into(new, page, rect, 90)     # 头朝右
            if out is not None:
                return
        out = new.new_page(width=A4_W, height=A4_H)
        out.show_pdf_page(rect, src, pno, rotate=270)     # 顺时针 90°：头朝右
        _overlay_annots(out, src, pno, rect, w / r.height, True)
    elif r.width > r.height + 1:
        sc = min(A4_W * 0.95 / r.width, A4_H * 0.95 / r.height)
        w, h = r.width * sc, r.height * sc
        rect = fitz.Rect((A4_W - w) / 2, (A4_H - h) / 2, (A4_W + w) / 2, (A4_H + h) / 2)
        if has_annots:
            out = _raster_into(new, page, rect, 0)
            if out is not None:
                return
        out = new.new_page(width=A4_W, height=A4_H)
        out.show_pdf_page(rect, src, pno, rotate=0)
        _overlay_annots(out, src, pno, rect, w / r.width, False)
    else:
        new.insert_pdf(src, from_page=pno, to_page=pno)


class Handler(BaseHTTPRequestHandler):
    server_version = "XJTUReimb/0.1"

    def log_message(self, fmt, *args):
        pass

    # ─────────── 基础 ───────────
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _payload(self):
        raw = self._body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _query(self):
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    # ─────────── 路由 ───────────
    def do_GET(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            if path.startswith("/api/"):
                return self.api_get(path)
            return self.static(path)
        except Exception:
            traceback.print_exc()
            self._json({"ok": False, "error": traceback.format_exc().splitlines()[-1]}, 500)

    def do_POST(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            return self.api_post(path)
        except Exception:
            traceback.print_exc()
            self._json({"ok": False, "error": traceback.format_exc().splitlines()[-1]}, 500)

    def static(self, path):
        if path in ("/", ""):
            path = "/index.html"
        fp = os.path.normpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if not fp.startswith(STATIC_DIR) or not os.path.isfile(fp):
            return self._send(404, "not found", "text/plain; charset=utf-8")
        ext = os.path.splitext(fp)[1].lower()
        with open(fp, "rb") as f:
            data = f.read()
        self._send(200, data, MIME.get(ext, "application/octet-stream"))

    # ─────────── GET API ───────────
    def api_get(self, path):
        conn = db.connect()
        try:
            if path == "/api/state":
                return self._json(self.state(conn))
            if path == "/api/update/status":
                pend = update_mod.read_pending(db.WORK)
                return self._json({
                    "ok": True,
                    "current": update_mod.APP_VERSION,
                    "repo": _setting(conn, "update_repo", ""),
                    "mode": _setting(conn, "update_mode", "auto"),
                    "pending": pend,
                    "last_check": _setting(conn, "update_last_check", ""),
                })

            if path == "/api/reconcile/scan":
                return self._json(reconcile_scan(conn))
            if path == "/api/orders/trash":
                rows = conn.execute("SELECT * FROM order_trash ORDER BY id DESC").fetchall()
                return self._json({"ok": True, "items": [dict(r) for r in rows]})
            if path == "/api/orders":
                q = self._query()
                flt = (q.get("filter") or ["open"])[0]
                where = "WHERE l.state IN ('open','partial')" if flt == "open" else ""
                if flt == "nobill":
                    where = "WHERE l.state='nobill'"
                rows = conn.execute(
                    "SELECT l.*, i.no AS inv_no FROM order_lines l LEFT JOIN invoices i ON i.id=l.invoice_id "
                    + where + " ORDER BY l.id DESC").fetchall()
                items = []
                for r in rows:
                    d = dict(r)
                    d["invoiced"] = invoiced_sum(conn, r["id"])
                    d["remain"] = round(line_pay(r) - d["invoiced"], 2)
                    items.append(d)
                return self._json({"ok": True, "items": items})
            if path == "/api/invoices":
                q = self._query()
                flt = (q.get("filter") or ["active"])[0]
                if flt == "inbox":
                    where = "WHERE i.state IN ('new','matched')"
                elif flt == "matched":
                    where = "WHERE i.state='matched'"
                elif flt == "all":
                    where = "WHERE 1=1"
                else:
                    where = "WHERE i.state NOT IN ('void')"
                rows = conn.execute(
                    "SELECT i.*, l.order_no AS order_no, l.shop AS order_shop, l.item AS order_item, "
                    "l.spec AS order_spec, l.order_time AS order_time, l.link AS order_link, "
                    "l.note AS order_note, l.paid AS order_paid, l.freight AS order_freight, "
                    "l.adj AS order_adj, l.paid+l.freight+l.adj+COALESCE(l.tax_diff,0) AS order_pay, "
                    "l.qty AS order_qty, l.unit_price AS order_unit, l.invoice_amount AS order_invoice_amount, "
                    "l.tax_diff AS order_tax_diff, l.import_batch AS order_import_batch, "
                    "l.order_status AS order_status, l.platform AS order_platform "
                    "FROM invoices i LEFT JOIN order_lines l ON l.id=i.order_line_id "
                    + where + " ORDER BY i.id DESC").fetchall()
                items = []
                for r in rows:
                    d = dict(r)
                    if d["state"] == "new":
                        lid, why, high = suggest_match(conn, r)
                        if lid:
                            line = conn.execute("SELECT * FROM order_lines WHERE id=?", (lid,)).fetchone()
                            if line:
                                d["suggest_line_id"] = lid
                                d["suggest_order_no"] = line["order_no"]
                                d["suggest_shop"] = line["shop"]
                                d["suggest_item"] = line["item"]
                                d["suggest_pay"] = round((line["paid"] or 0) + (line["freight"] or 0) + (line["adj"] or 0), 2)
                                d["suggest_reason"] = why
                    items.append(_attach_multi_info(conn, d))
                return self._json({"ok": True, "items": items})
            if path == "/api/batches":
                rows = conn.execute("SELECT * FROM batches ORDER BY date DESC, id DESC").fetchall()
                return self._json({"ok": True, "items": [db.batch_dict(conn, r) for r in rows]})
            if path.startswith("/api/batches/"):
                bid = urllib.parse.unquote(path.split("/api/batches/")[1])
                row = conn.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
                if not row:
                    return self._json({"ok": False, "error": "批次不存在"}, 404)
                b = db.batch_dict(conn, row)
                b["invoices"] = [_attach_multi_info(conn, dict(r)) for r in conn.execute(
                    "SELECT i.*, l.order_no AS order_no, l.shop AS order_shop, l.item AS order_item, "
                    "l.spec AS order_spec, l.order_time AS order_time, l.link AS order_link, "
                    "l.note AS order_note, l.paid AS order_paid, l.freight AS order_freight, "
                    "l.adj AS order_adj, l.paid+l.freight+l.adj+COALESCE(l.tax_diff,0) AS order_pay, "
                    "l.qty AS order_qty, l.unit_price AS order_unit, l.invoice_amount AS order_invoice_amount, "
                    "l.tax_diff AS order_tax_diff, l.import_batch AS order_import_batch, "
                    "l.order_status AS order_status, l.platform AS order_platform "
                    "FROM invoices i LEFT JOIN order_lines l ON l.id=i.order_line_id "
                    "WHERE i.batch_id=? ORDER BY i.id", (bid,))]
                return self._json({"ok": True, "batch": b})
            if path == "/api/stats":
                rows = conn.execute(
                    "SELECT i.*, b.pay AS batch_pay, b.arrived_at, b.date AS batch_date, "
                    "l.paid+l.freight+l.adj+COALESCE(l.tax_diff,0) AS order_pay, l.shop AS order_shop, l.item AS order_item, "
                    "l.spec AS order_spec, l.order_time AS order_time, l.link AS order_link, "
                    "l.note AS order_note, l.paid AS order_paid, l.freight AS order_freight, l.adj AS order_adj, "
                    "l.order_no AS order_no, l.qty AS order_qty, l.invoice_amount AS order_invoice_amount, "
                    "l.tax_diff AS order_tax_diff, l.import_batch AS order_import_batch "
                    "FROM invoices i JOIN batches b ON b.id=i.batch_id "
                    "LEFT JOIN order_lines l ON l.id=i.order_line_id "
                    "WHERE b.status='已到账' ORDER BY b.arrived_at DESC, i.id").fetchall()
                items = [dict(r) for r in rows]
                pay = round(sum((r["total"] or 0) for r in items), 2)
                return self._json({"ok": True, "items": items, "total": pay})
            if path == "/api/settings":
                return self._json({"ok": True, "settings": db.get_settings(conn)})
            if path == "/api/file":
                target = os.path.abspath((self._query().get("path") or [""])[0])
                root = os.path.abspath(db.ROOT)
                if not (target.startswith(root) and os.path.isfile(target)):
                    # 文件被挪过/改过名：按文件名在整个工作区里再找一次
                    base = os.path.basename(target)
                    found = None
                    for r, _, fs in os.walk(db.WORK):
                        if base in fs:
                            found = os.path.join(r, base)
                            break
                    target = found or target
                if not (target.startswith(root) and os.path.isfile(target)):
                    return self._json({"ok": False, "error": "文件不存在（可能被移动或改过名）"}, 404)
                ext = os.path.splitext(target)[1].lower()
                with open(target, "rb") as f:
                    data = f.read()
                return self._send(200, data, MIME.get(ext, "application/octet-stream"))
            return self._json({"ok": False, "error": "not found"}, 404)
        finally:
            conn.close()

    def state(self, conn):
        counts = {}
        counts["orders"] = conn.execute(
            "SELECT COUNT(*) c FROM order_lines WHERE state IN ('open','partial')").fetchone()["c"]
        counts["inbox"] = conn.execute(
            "SELECT COUNT(*) c FROM invoices WHERE state IN ('new','matched')").fetchone()["c"]
        counts["matched"] = conn.execute(
            "SELECT COUNT(*) c FROM invoices WHERE state='matched'").fetchone()["c"]
        counts["batches"] = conn.execute("SELECT COUNT(*) c FROM batches WHERE status!='已到账'").fetchone()["c"]
        counts["unreimb"] = conn.execute("SELECT COUNT(*) c FROM invoices WHERE state='dropped'").fetchone()["c"]
        counts["ordertrash"] = conn.execute("SELECT COUNT(*) c FROM order_trash").fetchone()["c"]
        money = conn.execute(
            "SELECT COALESCE(SUM(total),0) s FROM invoices WHERE batch_id IN "
            "(SELECT id FROM batches WHERE status='已到账')").fetchone()["s"]
        paid = conn.execute(
            "SELECT COALESCE(SUM(pay),0) s FROM batches WHERE status='已到账'").fetchone()["s"]
        count = conn.execute("SELECT COUNT(*) c FROM batches WHERE status='已到账'").fetchone()["c"]
        return {"ok": True, "counts": counts, "arrived_total": round(money, 2),
                "arrived_pay": round(paid, 2), "arrived_count": count,
                "settings": db.get_settings(conn), "root": db.ROOT, "work": db.WORK,
                "dirs": db.DIRS, "version": update_mod.APP_VERSION}

    # ─────────── POST API ───────────
    def api_post(self, path):
        conn = db.connect()
        try:
            if path == "/api/update/check":
                repo = _setting(conn, "update_repo", "")
                proxy = _setting(conn, "update_proxy", "")
                res = update_mod.check(repo, proxy=proxy)
                if res.get("ok"):
                    _log_update("检查 repo=%s proxy=%r -> 最新 %s%s" % (
                        repo, proxy, res.get("latest"), "（跳过证书校验）" if res.get("insecure") else ""))
                else:
                    _log_update("检查失败 repo=%s proxy=%r -> %s" % (repo, proxy, res.get("error")))
                _set_setting(conn, "update_last_check", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                conn.commit()
                if res.get("ok") and res.get("has_update"):
                    try:
                        update_mod.download(res, db.WORK, proxy=proxy)
                        res["downloaded"] = True
                    except Exception as e:
                        res["downloaded"] = False
                        res["download_error"] = str(e)
                return self._json(res)
            if path == "/api/update/apply":
                pend = update_mod.read_pending(db.WORK)
                if not pend:
                    return self._json({"ok": False, "error": "还没有下载好更新包，先点「检查更新」"})
                try:
                    update_mod.spawn_updater(db.ROOT, PORT)
                except Exception as e:
                    return self._json({"ok": False, "error": "启动更新器失败：%s" % e})
                threading.Timer(1.2, self.server.shutdown).start()
                return self._json({"ok": True, "restarting": True, "latest": pend.get("latest")})
            if path == "/api/orders/import":
                name = urllib.parse.unquote(self.headers.get("X-Filename") or "orders.xlsx")
                raw = self._body()
                tmp = _uniq_path(os.path.join(db.DIRS["tmp"], _safe_name(name)))
                with open(tmp, "wb") as f:
                    f.write(raw)
                stat = excelio.import_orders(conn, tmp)
                os.remove(tmp)
                return self._json({"ok": True, "stat": stat})

            if path == "/api/invoices/upload":
                name = _safe_name(urllib.parse.unquote(self.headers.get("X-Filename") or "invoice.pdf"))
                raw = self._body()
                dst = _uniq_path(os.path.join(db.DIRS["inbox"], name))
                with open(dst, "wb") as f:
                    f.write(raw)
                return self._json({"ok": True, "saved": dst})

            if path == "/api/invoices/scan":
                return self._json(self.scan_inbox(conn))

            m = re.match(r"^/api/invoices/(\d+)/reparse$", path)
            if m:
                inv_id = int(m.group(1))
                inv = conn.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
                if not inv or not inv["file_path"] or not os.path.isfile(inv["file_path"]):
                    return self._json({"ok": False, "error": "找不到发票原件"})
                info = invoice_parser.parse_invoice_pdf(inv["file_path"])
                conn.execute(
                    "UPDATE invoices SET no=?,date=?,buyer=?,buyer_tax=?,seller=?,seller_tax=?,item=?,qty=?,"
                    "amount=?,tax=?,total=?,flow=?,raw=? WHERE id=?",
                    (info["no"], info["date"], info["buyer"], info["buyer_tax"], info["seller"],
                     info["seller_tax"], info["item"], info["qty"], info["amount"], info["tax"],
                     info["total"], info["flow"], json.dumps(info, ensure_ascii=False), inv_id))
                if inv["batch_id"]:
                    self.recalc_batch(conn, inv["batch_id"])
                conn.commit()
                db.log_event(conn, "reparse", {"invoice": info["no"], "total": info["total"]})
                return self._json({"ok": True, "total": info["total"], "amount": info["amount"],
                                   "tax": info["tax"], "qty": info["qty"]})

            m = re.match(r"^/api/invoices/(\d+)/(match|drop|void|restore|nolink|delete|note)$", path)
            if m:
                inv_id, action = int(m.group(1)), m.group(2)
                data = self._payload()
                if action == "note":
                    conn.execute("UPDATE invoices SET note=? WHERE id=?", ((data.get("note") or "").strip(), inv_id))
                    conn.commit()
                    return self._json({"ok": True})
                if action == "delete":
                    inv = conn.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
                    if not inv:
                        return self._json({"ok": False, "error": "发票不存在"})
                    line_ids = invoice_order_ids(conn, inv_id)
                    if inv["file_path"] and os.path.isfile(inv["file_path"]):
                        d = os.path.join(db.DIRS["trash"], "删除发票_%s" % datetime.now().strftime("%Y%m%d_%H%M%S"))
                        os.makedirs(d, exist_ok=True)
                        try:
                            shutil.move(inv["file_path"], _uniq_path(os.path.join(d, os.path.basename(inv["file_path"]))))
                        except Exception:
                            pass
                    conn.execute("DELETE FROM invoices WHERE id=?", (inv_id,))
                    _unlink_invoice_orders(conn, inv_id, line_ids)
                    conn.commit()
                    db.log_event(conn, "delete_invoice", {"no": inv["no"]})
                    return self._json({"ok": True})
                if action == "nolink":
                    conn.execute("UPDATE invoices SET state='matched', order_line_id=NULL,"
                                 " match_reason='手动无需匹配', match_type='manual' WHERE id=?", (inv_id,))
                    db.log_event(conn, "no_order_match", {"id": inv_id})
                    conn.commit()
                    return self._json({"ok": True})
                if action == "match":
                    multi = data.get("order_line_ids") or []
                    if len(multi) > 1:
                        reason = data.get("reason") or "合并 %d 个订单" % len(multi)
                        try:
                            link_multi(conn, inv_id, multi, reason, "manual")
                        except Exception as e:
                            return self._json({"ok": False, "error": str(e)})
                        return self._json({"ok": True, "multi": len(multi)})
                    line_id = data.get("order_line_id")
                    manual = bool(line_id)
                    if not line_id:
                        inv = conn.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
                        line_id, reason = auto_match(conn, inv)
                        if not line_id:
                            return self._json({"ok": False, "error": reason})
                        link_invoice(conn, inv_id, int(line_id), reason, "auto")
                    else:
                        link_invoice(conn, inv_id, int(line_id), data.get("reason") or "手动指定的订单", "manual")
                    return self._json({"ok": True})
                if action == "drop":
                    note = (data.get("note") or "").strip()
                    conn.execute("UPDATE invoices SET state='dropped', batch_id=NULL, note=CASE WHEN ?<>'' THEN ? ELSE note END"
                                 " WHERE id=?", (note, note, inv_id))
                    inv = conn.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
                    if inv:
                        _move_to_unreimb(conn, inv)
                    db.log_event(conn, "drop_invoice", {"id": inv_id, "note": note})
                    conn.commit()
                    return self._json({"ok": True})
                if action == "void":
                    conn.execute("UPDATE invoices SET state='void' WHERE id=?", (inv_id,))
                    db.log_event(conn, "void_invoice", {"id": inv_id})
                    conn.commit()
                    return self._json({"ok": True})
                if action == "restore":
                    inv = conn.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
                    conn.execute("UPDATE invoices SET state='matched' WHERE id=? AND state IN ('dropped','void')", (inv_id,))
                    if inv and inv["file_path"] and os.path.isfile(inv["file_path"]):
                        month = (inv["date"] or "")[:7] or "未分类"
                        try:
                            p = move_file(inv["file_path"], os.path.join(db.DIRS["library_matched"], month))
                            conn.execute("UPDATE invoices SET file_path=? WHERE id=?", (p, inv_id))
                        except Exception:
                            pass
                    conn.commit()
                    return self._json({"ok": True})

            m = re.match(r"^/api/attachments/(\d+)/delete$", path)
            if m:
                aid = int(m.group(1))
                row = conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
                if row:
                    d = os.path.join(db.DIRS["trash"], "删除附件_%s" % datetime.now().strftime("%Y%m%d_%H%M%S"))
                    os.makedirs(d, exist_ok=True)
                    if row["path"] and os.path.isfile(row["path"]):
                        try:
                            shutil.move(row["path"], _uniq_path(os.path.join(d, os.path.basename(row["path"]))))
                        except Exception:
                            pass
                    conn.execute("DELETE FROM attachments WHERE id=?", (aid,))
                    conn.commit()
                return self._json({"ok": True})

            if path == "/api/batches":
                return self._json(self.create_batch(conn, self._payload()))

            m = re.match(r"^/api/orders/(\d+)/(note|void|restore|delete|invoice_amount|tax_diff)$", path)
            if m:
                oid, act = int(m.group(1)), m.group(2)
                data = self._payload()
                if act == "note":
                    conn.execute("UPDATE order_lines SET note=? WHERE id=?", (data.get("note", ""), oid))
                elif act == "tax_diff":
                    raw = data.get("tax_diff")
                    try:
                        v = float(raw) if raw not in (None, "", 0, "0") else 0.0
                    except Exception:
                        v = 0.0
                    conn.execute("UPDATE order_lines SET tax_diff=? WHERE id=?", (v, oid))
                elif act == "invoice_amount":
                    raw = data.get("invoice_amount")
                    try:
                        v = float(raw) if raw not in (None, "", 0, "0") else None
                    except Exception:
                        v = None
                    if v is not None and v <= 0:
                        v = None
                    conn.execute("UPDATE order_lines SET invoice_amount=? WHERE id=?", (v, oid))
                elif act == "void":
                    note = (data.get("note") or "").strip()
                    conn.execute("UPDATE order_lines SET state='nobill', note=CASE WHEN ?<>'' THEN ? ELSE note END WHERE id=?",
                                 (note, note, oid))
                elif act == "restore":
                    conn.execute("UPDATE order_lines SET state='open' WHERE id=?", (oid,))
                elif act == "delete":
                    conn.execute("DELETE FROM invoice_orders WHERE order_line_id=?", (oid,))
                    conn.execute("UPDATE invoices SET order_line_id=NULL,"
                                 " state=CASE WHEN batch_id IS NOT NULL THEN state ELSE 'new' END"
                                 " WHERE order_line_id=?", (oid,))
                    trash_order(conn, oid)
                conn.commit()
                db.log_event(conn, "order_" + act, {"id": oid})
                return self._json({"ok": True})

            m = re.match(r"^/api/batches/(.+?)/(step|rollback|upload|status|note|check|uncheck|category|print|remove|unbatch|pdf|destroy)$", path)
            if m:
                bid, action = urllib.parse.unquote(m.group(1)), m.group(2)
                if action == "upload":
                    return self._json(self.upload_batch(conn, bid))
                if action == "destroy":
                    b = conn.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
                    if not b:
                        return self._json({"ok": False, "error": "批次不存在"})
                    invs = conn.execute("SELECT * FROM invoices WHERE batch_id=?", (bid,)).fetchall()
                    paths = [i["file_path"] for i in invs if i["file_path"]]
                    for a in conn.execute("SELECT path FROM attachments WHERE batch_id=?", (bid,)):
                        paths.append(a["path"])
                    for c in conn.execute("SELECT uploaded FROM batch_checks WHERE batch_id=?", (bid,)):
                        paths.append(c["uploaded"])
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    trash_dir = os.path.join(db.DIRS["trash"], "%s_删除批次_%s" % (ts, bid))
                    for p in paths:
                        if p and os.path.isfile(p):
                            os.makedirs(trash_dir, exist_ok=True)
                            try:
                                shutil.move(p, _uniq_path(os.path.join(trash_dir, os.path.basename(p))))
                            except Exception:
                                pass
                    for base in (db.DIRS["batches"], db.DIRS["backup"], db.DIRS["archive"]):
                        d = os.path.join(base, bid)
                        if os.path.isdir(d):
                            os.makedirs(trash_dir, exist_ok=True)
                            try:
                                shutil.move(d, _uniq_path(os.path.join(trash_dir, bid)))
                            except Exception:
                                pass
                    line_ids = set()
                    for i in invs:
                        line_ids.update(invoice_order_ids(conn, i["id"]))
                        conn.execute("DELETE FROM invoice_orders WHERE invoice_id=?", (i["id"],))
                    conn.execute("DELETE FROM invoices WHERE batch_id=?", (bid,))
                    conn.execute("DELETE FROM batch_steps WHERE batch_id=?", (bid,))
                    conn.execute("DELETE FROM batch_checks WHERE batch_id=?", (bid,))
                    conn.execute("DELETE FROM attachments WHERE batch_id=?", (bid,))
                    conn.execute("DELETE FROM batches WHERE id=?", (bid,))
                    _recompute_line_states(conn, line_ids)
                    conn.commit()
                    db.log_event(conn, "destroy_batch", {"batch": bid, "invoices": [i["no"] for i in invs]})
                    return self._json({"ok": True, "destroyed": len(invs)})
                if action == "pdf":
                    p = self.latest_batch_pdf(conn, bid)
                    if p:
                        return self._json({"ok": True, "path": p})
                    out, n = self.merge_batch_pdf(conn, bid)
                    if not out:
                        return self._json({"ok": False, "error": "这一批还没有可打印的材料"})
                    return self._json({"ok": True, "path": out, "files": n})
                if action == "unbatch":
                    data = self._payload()
                    inv_id = data.get("invoice_id")
                    inv = conn.execute("SELECT * FROM invoices WHERE id=? AND batch_id=?", (inv_id, bid)).fetchone()
                    if not inv:
                        return self._json({"ok": False, "error": "这批里没有这张票"})
                    left = conn.execute("SELECT COUNT(*) c FROM invoices WHERE batch_id=?", (bid,)).fetchone()["c"]
                    if left <= 1:
                        return self._json({"ok": False, "error": "最后一张不能退回；整批不要的话直接删除批次"})
                    new_path = inv["file_path"]
                    if new_path and os.path.isfile(new_path):
                        try:
                            new_path = move_file(new_path, db.DIRS["library_matched"])
                        except Exception:
                            new_path = inv["file_path"]
                    conn.execute("UPDATE invoices SET state='matched', batch_id=NULL, file_path=? WHERE id=?",
                                 (new_path, inv_id))
                    # 删除这一批已经生成的打印件（内容变了，下次打印重新生成）
                    bdir = self._batch_dir(conn, bid)
                    if os.path.isdir(bdir):
                        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                        for f in os.listdir(bdir):
                            if f.lower().startswith("打印") and f.lower().endswith(".pdf"):
                                trash = os.path.join(db.DIRS["trash"], "批次旧打印件_%s" % ts)
                                os.makedirs(trash, exist_ok=True)
                                try:
                                    shutil.move(os.path.join(bdir, f),
                                                _uniq_path(os.path.join(trash, f)))
                                except Exception:
                                    pass
                    self.recalc_batch(conn, bid)
                    conn.commit()
                    db.log_event(conn, "batch_unbatch", {"batch": bid, "no": inv["no"]})
                    return self._json({"ok": True})
                if action == "remove":
                    data = self._payload()
                    inv_id = data.get("invoice_id")
                    note = (data.get("note") or "").strip()
                    inv = conn.execute("SELECT * FROM invoices WHERE id=? AND batch_id=?", (inv_id, bid)).fetchone()
                    if not inv:
                        return self._json({"ok": False, "error": "这批里没有这张发票"})
                    left = conn.execute("SELECT COUNT(*) c FROM invoices WHERE batch_id=?", (bid,)).fetchone()["c"]
                    if left <= 1:
                        return self._json({"ok": False, "error": "最后一张不能单独移出；整批不报的话，直接标「无法报销」"})
                    conn.execute("UPDATE invoices SET state='dropped', batch_id=NULL, note=CASE WHEN ?<>'' THEN ? ELSE note END"
                                 " WHERE id=?", (note, note, inv_id))
                    _move_to_unreimb(conn, inv)
                    _recompute_line_states(conn, invoice_order_ids(conn, inv_id))
                    self.recalc_batch(conn, bid)
                    conn.commit()
                    db.log_event(conn, "batch_remove_invoice", {"batch": bid, "no": inv["no"], "note": note})
                    return self._json({"ok": True})
                if action == "print":
                    out, n = self.merge_batch_pdf(conn, bid)
                    if not out:
                        return self._json({"ok": False, "error": "没有可以打印的材料"})
                    return self._json({"ok": True, "path": out, "files": n})
                data = self._payload()
                if action == "uncheck":
                    key = data.get("key")
                    row = conn.execute("SELECT uploaded FROM batch_checks WHERE batch_id=? AND key=?",
                                       (bid, key)).fetchone()
                    if row and row["uploaded"]:
                        d = os.path.join(db.DIRS["trash"], "撤销材料_%s_%s" % (bid, datetime.now().strftime("%H%M%S")))
                        os.makedirs(d, exist_ok=True)
                        try:
                            shutil.move(row["uploaded"], _uniq_path(os.path.join(d, os.path.basename(row["uploaded"]))))
                        except Exception:
                            pass
                        conn.execute("DELETE FROM attachments WHERE path=?", (row["uploaded"],))
                    conn.execute("UPDATE batch_checks SET done=0, uploaded=NULL WHERE batch_id=? AND key=?", (bid, key))
                    conn.commit()
                    return self._json({"ok": True})
                if action == "category":
                    cat = data.get("category", "")
                    conn.execute("UPDATE batches SET category=? WHERE id=?", (cat, bid))
                    irows = conn.execute("SELECT * FROM invoices WHERE batch_id=?", (bid,)).fetchall()
                    total = round(sum((r["total"] or 0) for r in irows), 2)
                    conn.execute("DELETE FROM batch_checks WHERE batch_id=?", (bid,))
                    for c in build_checks(irows, total, cat):
                        conn.execute("INSERT INTO batch_checks(batch_id,key,label,hint,done,stage) VALUES(?,?,?,?,0,?)",
                                     (bid, c["key"], c["label"], c.get("hint", ""), c.get("stage", "supp")))
                    conn.commit()
                    return self._json({"ok": True})
                if action == "check":
                    key = data.get("key")
                    if data.get("done"):
                        conn.execute("UPDATE batch_checks SET done=1 WHERE batch_id=? AND key=?", (bid, key))
                        conn.commit()
                        return self._json({"ok": True})
                    if key == "invoice_audit":
                        exists = conn.execute(
                            "SELECT 1 FROM batch_checks WHERE batch_id=? AND key=?", (bid, key)).fetchone()
                        if not exists:
                            conn.execute(
                                "INSERT INTO batch_checks(batch_id,key,label,hint,done,stage) VALUES(?,?,?,?,0,'submit')",
                                (bid, key, "官方发票审核单", "发票没过学校系统时补这张"))
                            conn.commit()
                    return self._json({"ok": True})
                if action == "step":
                    return self._json(self.step_done(conn, bid, data.get("key")))
                if action == "rollback":
                    return self._json(self.step_rollback(conn, bid, data.get("key")))
                if action == "status":
                    return self._json(self.set_status(conn, bid, data.get("status"), data.get("note")))
                if action == "note":
                    conn.execute("UPDATE batches SET note=? WHERE id=?", (data.get("note", ""), bid))
                    conn.commit()
                    return self._json({"ok": True})

            if path == "/api/reconcile/decide":
                data = self._payload()
                try:
                    oid = int(data.get("order_id") or 0)
                    iid = int(data.get("invoice_id") or 0)
                except Exception:
                    return self._json({"ok": False, "error": "参数不对"})
                action = data.get("action")
                order = conn.execute("SELECT * FROM order_lines WHERE id=?", (oid,)).fetchone()
                inv = conn.execute("SELECT * FROM invoices WHERE id=?", (iid,)).fetchone()
                if not order or not inv:
                    return self._json({"ok": False, "error": "订单或发票不存在了"})
                if action not in ("keep", "trash"):
                    return self._json({"ok": False, "error": "动作不对"})
                key = _order_key(order)
                label = "%s · %s" % ((order["shop"] or "").strip(), (order["item"] or "").strip()[:40])
                if action == "trash":
                    trash_order(conn, oid)
                conn.execute(
                    "INSERT OR REPLACE INTO reconcile_decisions(order_key,invoice_no,action,label,created_at)"
                    " VALUES(?,?,?,?,?)",
                    (key, inv["no"], action, label, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                conn.commit()
                db.log_event(conn, "reconcile_" + action, {"order": key, "invoice": inv["no"]})
                return self._json({"ok": True})
            m = re.match(r"^/api/reconcile/decisions/(\d+)/delete$", path)
            if m:
                conn.execute("DELETE FROM reconcile_decisions WHERE id=?", (int(m.group(1)),))
                conn.commit()
                return self._json({"ok": True})
            if path == "/api/orders/trash/clear":
                n = conn.execute("SELECT COUNT(*) c FROM order_trash").fetchone()["c"]
                conn.execute("DELETE FROM order_trash")
                conn.commit()
                db.log_event(conn, "order_trash_clear", {"count": n})
                return self._json({"ok": True, "cleared": n})

            m = re.match(r"^/api/orders/trash/(\d+)/(restore|delete)$", path)
            if m:
                tid, act = int(m.group(1)), m.group(2)
                row = conn.execute("SELECT * FROM order_trash WHERE id=?", (tid,)).fetchone()
                if not row:
                    return self._json({"ok": False, "error": "回收站里没有这条订单"})
                if act == "restore":
                    if row["order_no"]:
                        dup = conn.execute("SELECT 1 FROM order_lines WHERE order_no=? AND state IN ('open','partial')",
                                           (row["order_no"],)).fetchone()
                        if dup:
                            return self._json({"ok": False, "error": "待开票里已经有这个订单号，不用退回"})
                    vals = [row[c] for c in ORDER_TRASH_COLS]
                    cur = conn.execute("INSERT INTO order_lines(%s, state) VALUES(%s, 'open')" % (
                        ", ".join(ORDER_TRASH_COLS), ", ".join("?" * len(ORDER_TRASH_COLS))), vals)
                    conn.execute("DELETE FROM order_trash WHERE id=?", (tid,))
                    conn.commit()
                    db.log_event(conn, "order_trash_restore", {"id": tid})
                    return self._json({"ok": True, "id": cur.lastrowid})
                conn.execute("DELETE FROM order_trash WHERE id=?", (tid,))
                conn.commit()
                db.log_event(conn, "order_trash_delete", {"id": tid})
                return self._json({"ok": True})

            if path == "/api/orders/manual":
                d = self._payload()
                if not (d.get("item") or "").strip():
                    return self._json({"ok": False, "error": "商品名称必须填"})
                qty = float(d.get("qty") or 1)
                unit = float(d.get("unit_price") or 0)
                paid = float(d.get("paid") or (unit * qty))
                conn.execute(
                    "INSERT INTO order_lines(platform,order_no,order_time,order_status,shop,item,spec,qty,"
                    "unit_price,paid,freight,adj,link,receiver,note,state,created_at,import_batch)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (d.get("platform") or "手动", d.get("order_no") or "", d.get("order_time") or "",
                     "手动录入", d.get("shop") or "", d.get("item") or "", d.get("spec") or "", qty,
                     unit, paid, float(d.get("freight") or 0), float(d.get("adj") or 0),
                     d.get("link") or "", "", d.get("note") or "", "open", db.now(), "手动录入"))
                conn.commit()
                return self._json({"ok": True})

            if path == "/api/reset":
                return self._json(self.reset_data(conn, self._payload()))

            if path == "/api/export":
                data = self._payload()
                kind = data.get("kind", "ledger")
                stamp = datetime.now().strftime("%Y%m%d_%H%M")
                if kind == "missing":
                    out = os.path.join(db.DIRS["export"], "缺票清单_%s.xlsx" % stamp)
                    n = excelio.export_missing(conn, out)
                elif kind == "batch":
                    bid = data.get("id")
                    row = conn.execute("SELECT status FROM batches WHERE id=?", (bid,)).fetchone()
                    base = db.DIRS["archive"] if row and row["status"] == "已到账" else db.DIRS["batches"]
                    out_dir = os.path.join(base, bid)
                    os.makedirs(out_dir, exist_ok=True)
                    out = os.path.join(out_dir, "报销明细_%s.xlsx" % stamp)
                    n = excelio.export_batch(conn, out, bid)
                else:
                    out = os.path.join(db.DIRS["export"], "台账_%s.xlsx" % stamp)
                    n = excelio.export_ledger(conn, out)
                return self._json({"ok": True, "path": out, "rows": n})

            if path == "/api/settings":
                data = self._payload()
                for k, v in (data.get("settings") or {}).items():
                    db.set_setting(k, v, conn)
                conn.commit()
                cleaned = 0
                cutoff = _setting(conn, "order_cutoff", "")
                if cutoff:
                    cleaned = cleanup_old_orders(conn, cutoff)
                return self._json({"ok": True, "cleaned": cleaned})

            if path == "/api/heartbeat":
                with _LOCK:
                    LAST_BEAT["t"] = time.monotonic()
                    BYE_AT["t"] = None
                return self._json({"ok": True})

            if path == "/api/bye":
                with _LOCK:
                    BYE_AT["t"] = time.monotonic() + BYE_DELAY
                return self._json({"ok": True})

            if path == "/api/shutdown":
                self._json({"ok": True})
                threading.Timer(0.35, self.server.shutdown).start()
                return

            if path == "/api/open":
                target = os.path.abspath(self._payload().get("path", "") or "")
                root = os.path.abspath(db.ROOT)
                if not target.startswith(root):
                    return self._json({"ok": False, "error": "只能打开程序目录里的位置"})
                if not os.path.exists(target):
                    return self._json({"ok": False, "error": "路径不存在"})
                os.startfile(target)  # noqa: 仅 Windows
                return self._json({"ok": True})

            return self._json({"ok": False, "error": "not found"}, 404)
        finally:
            conn.close()

    # ─────────── 业务 ───────────
    # ─────────── 数据清理 ───────────
    def recalc_batch(self, conn, bid):
        inv_total = conn.execute("SELECT COALESCE(SUM(total),0) s FROM invoices WHERE batch_id=?",
                                 (bid,)).fetchone()["s"]
        pay = 0.0
        freight = adj = 0.0
        seen = set()
        for inv in conn.execute("SELECT id,order_line_id,total FROM invoices WHERE batch_id=?", (bid,)).fetchall():
            lids = invoice_order_ids(conn, inv["id"])
            if lids:
                for lid in lids:
                    if lid in seen:
                        continue          # 同一订单的多张发票，实付只算一次
                    seen.add(lid)
                    l = conn.execute("SELECT * FROM order_lines WHERE id=?", (lid,)).fetchone()
                    if l:
                        pay += line_pay(l)
                        freight += l["freight"] or 0
                        adj += l["adj"] or 0
                continue
            pay += inv["total"] or 0
        conn.execute("UPDATE batches SET inv_total=?, pay=?, freight=?, adj=? WHERE id=?",
                     (round(inv_total, 2), round(pay, 2), round(freight, 2), round(adj, 2), bid))

    def _trash(self, paths, tag):
        paths = [p for p in (paths or []) if p and os.path.isfile(p)]
        if not paths:
            return None
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        d = os.path.join(db.DIRS["trash"], "%s_%s" % (ts, tag))
        os.makedirs(d, exist_ok=True)
        for p in paths:
            try:
                shutil.move(p, _uniq_path(os.path.join(d, os.path.basename(p))))
            except Exception:
                pass
        return d

    def _clear_batches(self, conn):
        rows = conn.execute("SELECT * FROM batches").fetchall()
        for b in rows:
            for inv in conn.execute("SELECT * FROM invoices WHERE batch_id=?", (b["id"],)).fetchall():
                moved = None
                if inv["file_path"] and os.path.isfile(inv["file_path"]):
                    month = (inv["date"] or "")[:7] or "未分类"
                    try:
                        moved = move_file(inv["file_path"], os.path.join(db.DIRS["library_matched"], month))
                    except Exception:
                        moved = None
                conn.execute("UPDATE invoices SET state='matched', batch_id=NULL, file_path=COALESCE(?,file_path) WHERE id=?",
                             (moved, inv["id"]))
            for p in (os.path.join(db.DIRS["batches"], b["id"]),
                      os.path.join(db.DIRS["backup"], b["id"]),
                      os.path.join(db.DIRS["archive"], b["id"])):
                if os.path.isdir(p):
                    d = os.path.join(db.DIRS["trash"], "批次_%s_%s" % (b["id"], datetime.now().strftime("%H%M%S")))
                    os.makedirs(d, exist_ok=True)
                    try:
                        shutil.move(p, os.path.join(d, os.path.basename(p)))
                    except Exception:
                        pass
            conn.execute("DELETE FROM batch_steps WHERE batch_id=?", (b["id"],))
            conn.execute("DELETE FROM batch_checks WHERE batch_id=?", (b["id"],))
            conn.execute("DELETE FROM attachments WHERE batch_id=?", (b["id"],))
            conn.execute("DELETE FROM batches WHERE id=?", (b["id"],))
        conn.commit()
        return len(rows)

    def _clear_invoices(self, conn, state, tag):
        rows = conn.execute("SELECT * FROM invoices WHERE state=? AND batch_id IS NULL", (state,)).fetchall()
        self._trash([r["file_path"] for r in rows], tag)
        for r in rows:
            conn.execute("DELETE FROM invoices WHERE id=?", (r["id"],))
        conn.commit()
        return len(rows)

    def _empty_folder(self, folder, tag):
        if not os.path.isdir(folder):
            return 0
        files = []
        for root, _, fs in os.walk(folder):
            for f in fs:
                files.append(os.path.join(root, f))
        self._trash(files, tag)
        return len(files)

    def reset_data(self, conn, data):
        target = data.get("target")
        if (data.get("confirm") or "").strip() != "清空":
            return {"ok": False, "error": "确认文字不对"}
        if target == "orders":
            n = conn.execute("SELECT COUNT(*) c FROM order_lines").fetchone()["c"]
            conn.execute("UPDATE invoices SET order_line_id=NULL, state=CASE WHEN state='matched' THEN 'new' ELSE state END"
                         " WHERE order_line_id IS NOT NULL")
            conn.execute("DELETE FROM order_lines")
            conn.commit()
        elif target == "inbox":
            n = self._clear_invoices(conn, "new", "清空待识别")
            n += self._empty_folder(db.DIRS["inbox"], "清空待识别文件夹")
        elif target == "matched":
            n = self._clear_invoices(conn, "matched", "清空已匹配")
        elif target == "batches":
            n = self._clear_batches(conn)
            n += self._empty_folder(db.DIRS["batches"], "清空批次")
            n += self._empty_folder(db.DIRS["backup"], "清空批次备份")
        elif target == "all":
            n = self._clear_batches(conn)
            for st in ("new", "matched"):
                n += self._clear_invoices(conn, st, "清空全部")
            for st in ("dropped", "void"):
                n += self._clear_invoices(conn, st, "清空全部")
            n += self._empty_folder(db.DIRS["inbox"], "清空全部")
            n += self._empty_folder(db.DIRS["library"], "清空全部")
            n += self._empty_folder(db.DIRS["batches"], "清空全部")
            n += self._empty_folder(db.DIRS["backup"], "清空全部")
            n += self._empty_folder(db.DIRS["archive"], "清空全部")
            conn.execute("DELETE FROM order_lines")
            conn.commit()
        else:
            return {"ok": False, "error": "不认识的清理目标"}
        n += self.sweep_orphans(conn, "清理孤立文件")
        db.log_event(conn, "reset", {"target": target, "removed": n})
        conn.commit()
        return {"ok": True, "removed": n}

    def sweep_orphans(self, conn, tag="清理孤立文件"):
        """把工作区里数据库已经不认识的残留文件挪进回收站，顺手删掉空文件夹。

        规则：
        - 02_发票库：数据库里没有记录的 PDF 视为孤立
        - 03_报销批次 / 04_批次备份 / 05_已到账：整个批次目录都不在库里才清
        - 01_待识别发票：不动（可能是你刚丢进去还没扫描的）
        """
        known = set()
        for r in conn.execute("SELECT file_path FROM invoices WHERE file_path IS NOT NULL"):
            if r["file_path"]:
                known.add(os.path.abspath(r["file_path"]))
        for r in conn.execute("SELECT path FROM attachments WHERE path IS NOT NULL"):
            if r["path"]:
                known.add(os.path.abspath(r["path"]))
        for r in conn.execute("SELECT uploaded FROM batch_checks WHERE uploaded IS NOT NULL"):
            if r["uploaded"]:
                known.add(os.path.abspath(r["uploaded"]))
        live_batches = {r["id"] for r in conn.execute("SELECT id FROM batches")}

        moved = []
        for dirpath, _, files in os.walk(db.DIRS["library"]):
            for f in files:
                p = os.path.abspath(os.path.join(dirpath, f))
                if p not in known:
                    moved.append(p)

        for root_name in ("batches", "backup", "archive"):
            root = db.DIRS[root_name]
            if not os.path.isdir(root):
                continue
            for name in os.listdir(root):
                p = os.path.join(root, name)
                if not os.path.isdir(p) or name in live_batches:
                    continue
                for dirpath, _, files in os.walk(p):
                    for f in files:
                        moved.append(os.path.abspath(os.path.join(dirpath, f)))

        if moved:
            self._trash(moved, tag)
        for root_name in ("library", "batches", "backup", "archive"):
            db.remove_empty_dirs(db.DIRS[root_name])
        return len(moved)

    def scan_inbox(self, conn):
        added, dup, failed = [], [], []
        for name in sorted(os.listdir(db.DIRS["inbox"])):
            if not name.lower().endswith(".pdf"):
                continue
            src = os.path.join(db.DIRS["inbox"], name)
            try:
                info = invoice_parser.parse_invoice_pdf(src)
            except Exception as e:
                failed.append({"file": name, "error": str(e)})
                continue
            if conn.execute("SELECT 1 FROM invoices WHERE no=?", (info["no"],)).fetchone():
                # 重复发票：直接挪进回收站，不留在待识别里
                d = os.path.join(db.DIRS["trash"], "重复发票_%s" % datetime.now().strftime("%Y%m%d_%H%M%S"))
                os.makedirs(d, exist_ok=True)
                try:
                    shutil.move(src, _uniq_path(os.path.join(d, name)))
                except Exception:
                    pass
                dup.append({"file": name, "no": info["no"], "trashed": True})
                continue
            month = (info["date"] or "")[:7] or datetime.now().strftime("%Y-%m")
            dst_dir = os.path.join(db.DIRS["library_unmatched"], month)
            new_path = move_file(src, dst_dir, newname=invoice_file_name(info))
            conn.execute(
                "INSERT INTO invoices(no,date,buyer,buyer_tax,seller,seller_tax,item,qty,amount,tax,total,"
                "order_no_hint,file,file_path,orig_name,state,flow,created_at,raw)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (info["no"], info["date"], info["buyer"], info["buyer_tax"], info["seller"],
                 info["seller_tax"], info["item"], info["qty"], info["amount"], info["tax"],
                 info["total"], info["order_no_hint"], os.path.basename(new_path), new_path, name,
                 "new", info["flow"], db.now(), json.dumps(info, ensure_ascii=False)))
            inv_id = conn.execute("SELECT last_insert_rowid() id").fetchone()["id"]
            line_id, reason = auto_match(conn, conn.execute(
                "SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone())
            if line_id:
                link_invoice(conn, inv_id, line_id, reason)
            added.append({"file": name, "no": info["no"], "total": info["total"],
                          "matched": bool(line_id), "reason": reason})
        conn.commit()
        return {"ok": True, "added": added, "dup": dup, "failed": failed}

    def create_batch(self, conn, data):
        ids = [int(i) for i in data.get("invoice_ids") or []]
        if not ids:
            return {"ok": False, "error": "没有选发票"}
        rows = [conn.execute("SELECT * FROM invoices WHERE id=?", (i,)).fetchone() for i in ids]
        if any(r is None for r in rows):
            return {"ok": False, "error": "有发票不存在"}
        if any(r["state"] != "matched" or r["batch_id"] for r in rows):
            return {"ok": False, "error": "有发票已经进过批次，不能重复报"}

        date = data.get("date") or datetime.now().strftime("%Y-%m-%d")
        seq = 1
        while conn.execute("SELECT 1 FROM batches WHERE id=?", ("%s-%d" % (date, seq),)).fetchone():
            seq += 1
        bid = "%s-%d" % (date, seq)

        pay = 0.0
        freight = 0.0
        adj = 0.0
        seen_lines = set()
        for r in rows:
            lids = invoice_order_ids(conn, r["id"])
            if lids:
                for lid in lids:
                    if lid in seen_lines:
                        continue          # 一单多票 / 一票多单：实付只算一次
                    seen_lines.add(lid)
                    l = conn.execute("SELECT * FROM order_lines WHERE id=?", (lid,)).fetchone()
                    if l:
                        pay += line_pay(l)
                        freight += l["freight"] or 0
                        adj += l["adj"] or 0
                continue
            pay += r["total"] or 0
        inv_total = round(sum((r["total"] or 0) for r in rows), 2)

        checks = build_checks(rows, inv_total, data.get("category") or "")
        flows = {r["flow"] or "普通" for r in rows}

        moves = []
        batch_dir = os.path.join(db.DIRS["batches"], bid)
        inv_dir = os.path.join(batch_dir, "发票")
        backup_dir = os.path.join(db.DIRS["backup"], bid)
        os.makedirs(inv_dir, exist_ok=True)
        os.makedirs(backup_dir, exist_ok=True)
        for idx, r in enumerate(rows, 1):
            if r["file_path"] and os.path.isfile(r["file_path"]):
                # 1) 先留一份备份  2) 再移动进批次目录，名字前加序号
                bak = _uniq_path(os.path.join(backup_dir, os.path.basename(r["file_path"])))
                shutil.copy2(r["file_path"], bak)
                new_path = move_file(r["file_path"], inv_dir, record=moves,
                                     newname="%d-%s-%s元.pdf" % (idx, invoice_label(r["item"], r["seller"]),
                                                                 amount_text(r["total"])))
                conn.execute("UPDATE invoices SET file_path=?, file=? WHERE id=?",
                             (new_path, os.path.basename(new_path), r["id"]))
            conn.execute("UPDATE invoices SET state='batched', batch_id=? WHERE id=?", (bid, r["id"]))

        db.add_batch(conn, bid, date, data.get("acct") or "办公用品", data.get("note") or "",
                     round(pay, 2), inv_total, round(freight, 2), round(adj, 2), checks)
        db.log_event(conn, "create_batch", {"batch": bid, "moves": moves, "invoices": [r["no"] for r in rows]})
        conn.commit()
        return {"ok": True, "id": bid}

    def step_done(self, conn, bid, key):
        if not key:
            return {"ok": False, "error": "缺少步骤"}
        conn.execute("UPDATE batch_steps SET done=1, done_at=? WHERE batch_id=? AND key=?",
                     (db.now(), bid, key))
        if key == "submit":
            conn.execute("UPDATE batches SET status='待财务审核' WHERE id=?", (bid,))
        elif key == "print":
            conn.execute("UPDATE batches SET status='待投递' WHERE id=?", (bid,))
        db.log_event(conn, "step_done", {"batch": bid, "key": key})
        conn.commit()
        return {"ok": True}

    def step_rollback(self, conn, bid, key):
        row = conn.execute("SELECT seq FROM batch_steps WHERE batch_id=? AND key=?", (bid, key)).fetchone()
        if not row:
            return {"ok": False, "error": "步骤不存在"}
        conn.execute("UPDATE batch_steps SET done=0, done_at=NULL WHERE batch_id=? AND seq>=?",
                     (bid, row["seq"]))
        remain = conn.execute(
            "SELECT key FROM batch_steps WHERE batch_id=? AND done=0 ORDER BY seq LIMIT 1", (bid,)).fetchone()
        status = "待投递" if remain and remain["key"] == "submit" else "待打印签字"
        conn.execute("UPDATE batches SET status=? WHERE id=?", (status, bid))
        conn.commit()
        return {"ok": True}

    def set_status(self, conn, bid, status, note=None):
        if status not in ("待财务审核", "被打回", "已到账"):
            return {"ok": False, "error": "不支持的状态"}
        if status == "已到账":
            conn.execute("UPDATE batches SET status='已到账', arrived_at=? WHERE id=?", (db.now(), bid))
            src = os.path.join(db.DIRS["batches"], bid)
            dst = os.path.join(db.DIRS["archive"], bid)
            if os.path.isdir(src):
                os.makedirs(db.DIRS["archive"], exist_ok=True)
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                shutil.move(src, dst)
            bak = os.path.join(db.DIRS["backup"], bid)
            if os.path.isdir(bak):
                shutil.rmtree(bak, ignore_errors=True)
            for r in conn.execute("SELECT file_path FROM invoices WHERE batch_id=?", (bid,)).fetchall():
                if r["file_path"]:
                    conn.execute("UPDATE invoices SET file_path=? WHERE file_path=?",
                                 (r["file_path"].replace(os.path.join(db.DIRS["batches"], bid),
                                                         os.path.join(db.DIRS["archive"], bid)), r["file_path"]))
        else:
            conn.execute("UPDATE batches SET status=? WHERE id=?", (status, bid))
        if note is not None:
            conn.execute("UPDATE batches SET note=? WHERE id=?", (note, bid))
        db.log_event(conn, "batch_status", {"batch": bid, "status": status})
        conn.commit()
        return {"ok": True}

    def upload_batch(self, conn, bid):
        q = self._query()
        kind = (q.get("kind") or ["attach"])[0]
        name = _safe_name(urllib.parse.unquote(self.headers.get("X-Filename") or "attachment.bin"))
        raw = self._body()
        sub = "附件" if kind == "attach" else "材料"
        d = os.path.join(db.DIRS["batches"], bid, sub)
        os.makedirs(d, exist_ok=True)

        # 同一项重新上传：旧文件挪去回收站，别留在打印里
        trash_dir = os.path.join(db.DIRS["trash"], "旧材料_%s_%s" % (bid, datetime.now().strftime("%H%M%S")))
        olds = []
        if kind == "asset":
            olds = conn.execute("SELECT * FROM attachments WHERE batch_id=? AND kind='asset'", (bid,)).fetchall()
        elif kind.startswith("check:"):
            key0 = kind.split(":", 1)[1]
            prev = conn.execute("SELECT uploaded FROM batch_checks WHERE batch_id=? AND key=?", (bid, key0)).fetchone()
            if prev and prev["uploaded"]:
                olds = conn.execute("SELECT * FROM attachments WHERE path=?", (prev["uploaded"],)).fetchall()
        for old in olds:
            if old["path"] and os.path.isfile(old["path"]):
                os.makedirs(trash_dir, exist_ok=True)
                try:
                    shutil.move(old["path"], _uniq_path(os.path.join(trash_dir, os.path.basename(old["path"]))))
                except Exception:
                    pass
            conn.execute("DELETE FROM attachments WHERE id=?", (old["id"],))

        dst = _uniq_path(os.path.join(d, name))
        with open(dst, "wb") as f:
            f.write(raw)
        conn.execute("INSERT INTO attachments(batch_id,name,path,size,kind,created_at) VALUES(?,?,?,?,?,?)",
                     (bid, os.path.basename(dst), dst, len(raw), kind, db.now()))
        warn = ""
        vkey = kind.split(":", 1)[1] if kind.startswith("check:") else (kind if kind in ("asset", "contract") else "")
        if vkey:
            okv, msg = validate_material(dst, vkey)
            if msg:
                warn = msg
        if kind.startswith("check:"):
            key = kind.split(":", 1)[1]
            conn.execute("UPDATE batch_checks SET done=1, uploaded=? WHERE batch_id=? AND key=?",
                         (dst, bid, key))
            if key == "fixed_sheet":
                # 集成单据里已经含报销单，资产登记那一步直接算完成
                conn.execute("UPDATE batch_steps SET done=1, done_at=? WHERE batch_id=? AND key='asset'",
                             (db.now(), bid))
        db.log_event(conn, "upload", {"batch": bid, "kind": kind, "name": os.path.basename(dst)})
        conn.commit()
        return {"ok": True, "path": dst, "warn": warn}

    def _batch_dir(self, conn, bid):
        row = conn.execute("SELECT status FROM batches WHERE id=?", (bid,)).fetchone()
        base = db.DIRS["archive"] if row and row["status"] == "已到账" else db.DIRS["batches"]
        return os.path.join(base, bid)

    def latest_batch_pdf(self, conn, bid):
        d = self._batch_dir(conn, bid)
        if not os.path.isdir(d):
            return None
        files = [os.path.join(d, f) for f in os.listdir(d)
                 if f.lower().startswith("打印") and f.lower().endswith(".pdf")]
        if not files:
            return None
        files.sort(key=os.path.getmtime, reverse=True)
        return files[0]

    def merge_batch_pdf(self, conn, bid):
        """把这一批的材料 + 发票按顺序拼成一个 PDF，放在这一批的文件夹里。"""
        try:
            import fitz
        except Exception:
            return None, 0
        files = []
        seen = set()

        def add(p, kind="attach", key=""):
            if p and os.path.isfile(p) and p not in seen:
                seen.add(p)
                files.append({"path": p, "kind": kind, "key": key})

        for a in conn.execute("SELECT path FROM attachments WHERE batch_id=? AND kind='asset' ORDER BY id DESC LIMIT 1", (bid,)):
            add(a["path"], "asset")
        for c in conn.execute("SELECT uploaded,key FROM batch_checks WHERE batch_id=? AND key!='asset_pic' ORDER BY id", (bid,)):
            add(c["uploaded"], "check", c["key"])
        for a in conn.execute("SELECT path FROM attachments WHERE batch_id=? AND kind='attach' ORDER BY id", (bid,)):
            add(a["path"], "attach")
        for i in conn.execute("SELECT file_path FROM invoices WHERE batch_id=? ORDER BY id", (bid,)):
            add(i["file_path"], "invoice")

        if not files:
            return None, 0
        out_dir = self._batch_dir(conn, bid)
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, "打印件_%s.pdf" % datetime.now().strftime("%Y%m%d_%H%M%S"))
        new = fitz.open()
        for item in files:
            f = item["path"]
            if f.lower().endswith(".pdf"):
                try:
                    src = fitz.open(f)
                    if item["kind"] == "invoice":
                        for pno in range(src.page_count):
                            _add_invoice_page(new, src, pno)
                    else:
                        # 低耐值入库单第二页是存档联，打印时不要
                        limit = 1 if (item["kind"] == "check" and item["key"] == "approval_low") else src.page_count
                        for pno in range(min(limit, src.page_count)):
                            _add_pdf_page(new, src, pno)
                    src.close()
                except Exception:
                    continue
            else:
                try:
                    page = new.new_page(width=595, height=842)
                    try:
                        pix = fitz.Pixmap(f)
                        wide = pix.width > pix.height
                        pix = None
                    except Exception:
                        wide = False
                    page.insert_image(page.rect, filename=f, rotate=90 if wide else 0)
                except Exception:
                    continue
        if new.page_count == 0:
            new.close()
            return None, 0
        new.save(out)
        new.close()
        db.log_event(conn, "print_merge", {"batch": bid, "files": len(files)})
        conn.commit()
        return out, len(files)



def _port_alive(port):
    s = socket.socket()
    s.settimeout(0.4)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _open_browser(port=None):
    try:
        import webbrowser
        webbrowser.open("http://127.0.0.1:%d" % (port or PORT))
    except Exception:
        pass


def _fatal_box(msg):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, "YKL西交报销助手 · 启动失败", 0x10)
    except Exception:
        pass


def migrate_print_pdfs():
    """老版本把合并打印件放在 07_导出，名字里带批次号；这里顺手挪回批次目录。"""
    d = db.DIRS["export"]
    if not os.path.isdir(d):
        return 0
    moved = 0
    conn = db.connect()
    try:
        for f in os.listdir(d):
            if not (f.startswith("打印") and f.lower().endswith(".pdf")):
                continue
            parts = f.split("_")
            if len(parts) < 2:
                continue
            bid = parts[1]
            row = conn.execute("SELECT status FROM batches WHERE id=?", (bid,)).fetchone()
            if not row:
                continue
            base = db.DIRS["archive"] if row["status"] == "已到账" else db.DIRS["batches"]
            target = os.path.join(base, bid)
            os.makedirs(target, exist_ok=True)
            try:
                shutil.move(os.path.join(d, f), os.path.join(target, f))
                moved += 1
            except Exception:
                pass
    finally:
        conn.close()
    return moved


def _update_boot_check(srv):
    """启动后台检查一次更新；有新版就下好放在工作区，等下次启动（或点按钮）安装。"""
    time.sleep(5)
    try:
        conn = db.connect()
        repo = _setting(conn, "update_repo", "")
        mode = _setting(conn, "update_mode", "auto")
        last = _setting(conn, "update_last_check", "")
        conn.close()
        if not repo or mode == "off":
            return
        if last:
            try:
                age = time.time() - datetime.strptime(last, "%Y-%m-%d %H:%M:%S").timestamp()
                if 0 <= age < 6 * 3600:
                    return
            except Exception:
                pass
        res = update_mod.check(repo, proxy=proxy)
        if not res.get("ok"):
            _log_update("启动检查失败 repo=%s proxy=%r -> %s" % (repo, proxy, res.get("error")))
        conn = db.connect()
        _set_setting(conn, "update_last_check", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        conn.commit()
        conn.close()
        if res.get("ok") and res.get("has_update") and not update_mod.read_pending(db.WORK):
            try:
                update_mod.download(res, db.WORK, proxy=proxy)
                print("发现新版本 %s，已下载，重启后自动安装" % res.get("latest"))
            except Exception as e:
                print("下载更新失败：%s" % e)
    except Exception:
        pass


def _is_our_app(port):
    """确认这个端口上跑的是本程序，而不是别的服务。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/state" % port, timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8"))
        return bool(d.get("ok")) and "version" in d
    except Exception:
        return False


def _running_port():
    """上次启动用的端口（自动换过端口时，避免重复起第二个实例）。"""
    try:
        p = os.path.join(db.DIRS["data"], "port.txt")
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                port = int(f.read().strip())
            if 1 <= port <= 65535 and _is_our_app(port):
                return port
    except Exception:
        pass
    if _is_our_app(PORT):
        return PORT
    return None


def _pick_server(preferred):
    """端口被占用/被系统排除时自动往后找一个能用的。"""
    cands = [preferred] + [preferred + i for i in range(1, 16)]
    for p in cands:
        if not (1 <= p <= 65535):
            continue
        if _port_alive(p):
            # 已经有人在监听：Windows 上 SO_REUSEADDR 会允许重复绑定，必躲开
            continue
        try:
            return ThreadingHTTPServer(("127.0.0.1", p), Handler), p
        except OSError:
            continue
    # 再让系统随便给一个空闲端口
    for _ in range(5):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            return srv, srv.server_address[1]
        except OSError:
            continue
    return None, None


def main():
    global PORT
    try:
        import openpyxl  # noqa: F401
        import fitz  # noqa: F401
    except ImportError as e:
        print("缺少依赖：%s" % e)
        print("请先运行：  python -m pip install pymupdf openpyxl")
        _fatal_box("缺少依赖：%s\n\n请先在命令行运行：\npython -m pip install pymupdf openpyxl" % e)
        return

    try:
        db.init_db()
    except Exception:
        msg = traceback.format_exc()
        try:
            os.makedirs(db.DIRS["logs"], exist_ok=True)
            with open(os.path.join(db.DIRS["logs"], "启动失败.log"), "w", encoding="utf-8") as f:
                f.write(msg)
        except Exception:
            pass
        print(msg)
        _fatal_box("启动失败，详情见：\n" + os.path.join(db.DIRS["logs"], "启动失败.log"))
        return

    # 已经开着一个了：直接把浏览器叫起来，不再起第二个
    running = _running_port()
    if running:
        _open_browser(running)
        return

    try:
        migrate_print_pdfs()
    except Exception:
        pass

    # 设置过「只看这个日期之后」的，启动时把更旧的待开票订单清掉
    try:
        conn = db.connect()
        cutoff = _setting(conn, "order_cutoff", "")
        if cutoff:
            cleanup_old_orders(conn, cutoff)
        conn.close()
    except Exception:
        pass

    # 上次已经下载好更新包：自动装上去（装完新进程会由更新器拉起来）
    try:
        conn = db.connect()
        mode = _setting(conn, "update_mode", "auto")
        repo = _setting(conn, "update_repo", "")
        pend = update_mod.read_pending(db.WORK)
        conn.close()
        if pend and repo and mode == "auto":
            print("发现已下载的新版本 %s，正在安装…" % pend.get("latest", ""))
            update_mod.spawn_updater(db.ROOT, PORT)
            time.sleep(0.5)
            return
    except Exception:
        traceback.print_exc()

    srv, actual = _pick_server(PORT)
    if srv is None:
        _fatal_box("端口 %d 附近都被占用，启动失败。\n\n可以设置环境变量 REIMB_PORT 换一个端口再试。" % PORT)
        return
    if actual != PORT:
        print("端口 %d 被占用或被系统排除，已自动改用 %d" % (PORT, actual))
    PORT = actual
    try:
        with open(os.path.join(db.DIRS["data"], "port.txt"), "w", encoding="utf-8") as f:
            f.write(str(actual))
    except Exception:
        pass

    print("=" * 56)
    print(" YKL西交报销助手 v%s" % update_mod.APP_VERSION)
    print(" 地址：http://127.0.0.1:%d" % PORT)
    print(" 工作区：%s" % db.WORK)
    print(" 关掉网页就自动退出（约 %d 秒后）" % BYE_DELAY)
    print("=" * 56)
    threading.Thread(target=watchdog, args=(srv,), daemon=True).start()
    threading.Thread(target=_update_boot_check, args=(srv,), daemon=True).start()
    if os.environ.get("REIMB_NO_BROWSER") != "1":
        _open_browser()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        msg = traceback.format_exc()
        try:
            os.makedirs(db.DIRS["logs"], exist_ok=True)
            with open(os.path.join(db.DIRS["logs"], "启动失败.log"), "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass
        _fatal_box("程序异常退出，详情见：\n" + os.path.join(db.DIRS["logs"], "启动失败.log"))















