# -*- coding: utf-8 -*-
"""SQLite 数据层：建库、建表、常用查询。"""
import os
import sys
import sqlite3
import json
import shutil
import time
from datetime import datetime

FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))) if FROZEN else os.path.dirname(os.path.abspath(__file__))
# exe 版：数据放在 exe 旁边；源码版：数据放在 app 的上一级
ROOT = os.environ.get("REIMB_ROOT") or (os.path.dirname(sys.executable) if FROZEN else os.path.dirname(APP_DIR))

# 所有生成的东西都收进「工作区」，按流程顺序编号
WORK = os.path.join(ROOT, "工作区")

DIRS = {
    "work": WORK,
    "inbox": os.path.join(WORK, "01_待识别发票"),
    "library": os.path.join(WORK, "02_发票库"),
    "library_unmatched": os.path.join(WORK, "02_发票库", "未匹配"),
    "library_matched": os.path.join(WORK, "02_发票库", "已匹配"),
    "batches": os.path.join(WORK, "03_报销批次"),
    "backup": os.path.join(WORK, "04_批次备份"),
    "archive": os.path.join(WORK, "05_已到账"),
    "unreimb": os.path.join(WORK, "06_无法报销"),
    "export": os.path.join(WORK, "07_导出"),
    "data": os.path.join(WORK, "08_数据"),
    "logs": os.path.join(WORK, "09_日志"),
    "trash": os.path.join(WORK, "回收站"),
    "tmp": os.path.join(WORK, "08_数据", "tmp"),
}

# 老名字 → 新目录
RENAMES = [
    ("收件箱", "inbox", "01_待识别发票"),
    ("发票库", "library", "02_发票库"),
    ("批次", "batches", "03_报销批次"),
    ("备份", "backup", "04_批次备份"),
    ("归档", "archive", "05_已到账"),
    ("无法报销", "unreimb", "06_无法报销"),
    ("导出", "export", "07_导出"),
    ("数据", "data", "08_数据"),
    ("日志", "logs", "09_日志"),
]

DB_PATH = os.path.join(DIRS["data"], "data.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS order_lines(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  platform TEXT, order_no TEXT, order_time TEXT, order_status TEXT, shop TEXT,
  item TEXT, spec TEXT, qty REAL, unit_price REAL, paid REAL, freight REAL DEFAULT 0,
  adj REAL DEFAULT 0, link TEXT, receiver TEXT, note TEXT DEFAULT '',
  invoice_amount REAL,
  tax_diff REAL DEFAULT 0,
  items_json TEXT DEFAULT '',
  import_batch TEXT DEFAULT '',
  state TEXT DEFAULT 'open',
  invoice_id INTEGER, batch_id TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ol_order ON order_lines(order_no);
CREATE INDEX IF NOT EXISTS idx_ol_state ON order_lines(state);

CREATE TABLE IF NOT EXISTS order_trash(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  platform TEXT, order_no TEXT, order_time TEXT, order_status TEXT, shop TEXT,
  item TEXT, spec TEXT, qty REAL, unit_price REAL, paid REAL, freight REAL DEFAULT 0,
  adj REAL DEFAULT 0, link TEXT, receiver TEXT, note TEXT DEFAULT '',
  invoice_amount REAL, tax_diff REAL DEFAULT 0, items_json TEXT DEFAULT '',
  import_batch TEXT DEFAULT '', created_at TEXT, deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ot_order ON order_trash(order_no);

CREATE TABLE IF NOT EXISTS reconcile_decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_key TEXT, invoice_no TEXT, action TEXT, label TEXT DEFAULT '', created_at TEXT,
  UNIQUE(order_key, invoice_no)
);

CREATE TABLE IF NOT EXISTS invoices(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  no TEXT UNIQUE, date TEXT, buyer TEXT, buyer_tax TEXT, seller TEXT, seller_tax TEXT,
  item TEXT, qty REAL, amount REAL, tax REAL, total REAL,
  order_no_hint TEXT, file TEXT, file_path TEXT, orig_name TEXT,
  state TEXT DEFAULT 'new', flow TEXT DEFAULT '普通',
  order_line_id INTEGER, batch_id TEXT, note TEXT DEFAULT '', created_at TEXT, raw TEXT,
  match_reason TEXT DEFAULT '', match_type TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_inv_state ON invoices(state);

CREATE TABLE IF NOT EXISTS batches(
  id TEXT PRIMARY KEY, date TEXT, acct TEXT, status TEXT, pay REAL, inv_total REAL,
  freight REAL DEFAULT 0, adj REAL DEFAULT 0, note TEXT DEFAULT '',
  created_at TEXT, arrived_at TEXT, dir TEXT, category TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS batch_steps(
  batch_id TEXT, key TEXT, seq INTEGER, label TEXT,
  done INTEGER DEFAULT 0, done_at TEXT,
  PRIMARY KEY(batch_id, key)
);

CREATE TABLE IF NOT EXISTS batch_checks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id TEXT, key TEXT, label TEXT, hint TEXT, done INTEGER DEFAULT 0, uploaded TEXT,
  stage TEXT DEFAULT 'supp'
);

CREATE TABLE IF NOT EXISTS attachments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id TEXT, name TEXT, path TEXT, size INTEGER, kind TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS invoice_orders(
  invoice_id INTEGER, order_line_id INTEGER, PRIMARY KEY(invoice_id, order_line_id)
);

CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT, action TEXT, detail TEXT
);

CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY, value TEXT
);

CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY, value TEXT
);
"""

STEP_DEFS = [
    ("create", "创建"),
    ("supp", "完善补充材料"),
    ("asset", "资产系统登记并生成报销单"),
    ("print", "打印"),
    ("submit", "投递"),
]

DEFAULT_SETTINGS = {
    "theme": "light",
    "accent": "blue",
    "order_sort": "amount",
    "inv_sort": "amount",
    "match_sort": "amount",
    "stat_sort": "date",
    "taobao": "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm",
    "jd": "https://order.jd.com/center/list.action",
    "asset": "https://jdcw.xjtu.edu.cn/",
    "fixed": "https://gzc.xjtu.edu.cn/",
    "low": "https://gzc.xjtu.edu.cn/",
    "funds": "",
    "asset_prefix": "姓",
    "update_repo": "fewoot/xjtu-reimburse-helper",
    "update_proxy": "",
    "update_mode": "auto",
    "update_last_check": "",
    "order_cutoff": "",
    "buyer_name": "西安交通大学",
    "buyer_tax": "12100000435230200R",
    "buyer_addr": "陕西省西安市咸宁西路28号",
    "buyer_bank": "西安市工商行互助路支行",
    "buyer_account": "3700023509088100314",
    "buyer_phone": "",
    "buyer_email": "",
    "low_value_threshold": "500",
    "asset_threshold": "1000",
    "contract_threshold": "50000",
    "trash_days": "90",
}


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _move_tree(old, new):
    """把 old 挪到 new；new 已存在时只补搬缺的东西。"""
    if not os.path.isdir(old):
        return
    if not os.path.exists(new):
        os.makedirs(os.path.dirname(new), exist_ok=True)
        try:
            shutil.move(old, new)
            return
        except Exception:
            pass
    os.makedirs(new, exist_ok=True)
    for name in os.listdir(old):
        src, dst = os.path.join(old, name), os.path.join(new, name)
        if not os.path.exists(dst):
            try:
                shutil.move(src, dst)
            except Exception:
                pass
    try:
        if not os.listdir(old):
            os.rmdir(old)
    except Exception:
        pass


def migrate_legacy():
    """两代目录结构都往新结构上并：根目录散的 → 工作区；工作区老名字 → 编号名字。"""
    for old_name, key, new_name in RENAMES:
        _move_tree(os.path.join(ROOT, old_name), DIRS[key])
        _move_tree(os.path.join(WORK, old_name), DIRS[key])


def ensure_dirs():
    for p in DIRS.values():
        os.makedirs(p, exist_ok=True)


def connect():
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    migrate_legacy()
    ensure_dirs()
    conn = connect()
    conn.executescript(SCHEMA)
    # 老库补列
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(batch_checks)")]
    if "stage" not in cols:
        conn.execute("ALTER TABLE batch_checks ADD COLUMN stage TEXT DEFAULT 'supp'")
    icols = [r["name"] for r in conn.execute("PRAGMA table_info(invoices)")]
    for col in ("match_reason", "match_type"):
        if col not in icols:
            conn.execute("ALTER TABLE invoices ADD COLUMN %s TEXT DEFAULT ''" % col)
    bcols = [r["name"] for r in conn.execute("PRAGMA table_info(batches)")]
    if "category" not in bcols:
        conn.execute("ALTER TABLE batches ADD COLUMN category TEXT DEFAULT ''")
    ocols = [r["name"] for r in conn.execute("PRAGMA table_info(order_lines)")]
    if "invoice_amount" not in ocols:
        conn.execute("ALTER TABLE order_lines ADD COLUMN invoice_amount REAL")
    if "tax_diff" not in ocols:
        conn.execute("ALTER TABLE order_lines ADD COLUMN tax_diff REAL DEFAULT 0")
    if "items_json" not in ocols:
        conn.execute("ALTER TABLE order_lines ADD COLUMN items_json TEXT DEFAULT ''")
    if "import_batch" not in ocols:
        conn.execute("ALTER TABLE order_lines ADD COLUMN import_batch TEXT DEFAULT ''")
        # 老数据没记批次，用导入时间（精确到分钟）当批次标签
        conn.execute("UPDATE order_lines SET import_batch=substr(created_at,1,16) WHERE import_batch=''")
    # 老数据：同一订单号被拆成多行（一商品一行），合并成一行
    merged_flag = conn.execute("SELECT value FROM settings WHERE key='orders_merged_v1'").fetchone()
    if not merged_flag:
        merge_split_orders(conn)
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('orders_merged_v1','1')")
    # 淘宝的「实付金额」本来就已经含运费，老数据里加了两遍，这里修一次
    fixed = conn.execute("SELECT value FROM settings WHERE key='freight_fixed'").fetchone()
    if not fixed:
        conn.execute("UPDATE order_lines SET paid=round(paid-freight,2) WHERE platform='淘宝' AND freight>0")
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('freight_fixed','1')")
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, str(v)))
    # 老库里的旧默认值（学校系统网址 / 经费 / 前缀）升级一次
    mig = conn.execute("SELECT value FROM settings WHERE key='defaults_v2'").fetchone()
    if not mig:
        old_asset = ("", "https://zc.xjtu.edu.cn", "https://zc.xjtu.edu.cn/")
        for key, newval in (("asset", DEFAULT_SETTINGS["asset"]),
                            ("fixed", DEFAULT_SETTINGS["fixed"]),
                            ("low", DEFAULT_SETTINGS["low"])):
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if row is None or (row["value"] or "").strip() in old_asset:
                conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, newval))
        row = conn.execute("SELECT value FROM settings WHERE key='funds'").fetchone()
        if row is None or not (row["value"] or "").strip():
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('funds',?)",
                         (DEFAULT_SETTINGS["funds"],))
        row = conn.execute("SELECT value FROM settings WHERE key='asset_prefix'").fetchone()
        if row is None or (row["value"] or "").strip() in ("", "苑"):
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('asset_prefix','姓')")
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('defaults_v2','1')")
    if not conn.execute("SELECT 1 FROM settings WHERE key='defaults_v3'").fetchone():
        row = conn.execute("SELECT value FROM settings WHERE key='update_repo'").fetchone()
        if row is None or not (row["value"] or "").strip():
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('update_repo',?)", (DEFAULT_SETTINGS["update_repo"],))
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('defaults_v3','1')")
    conn.commit()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key='trash_days'").fetchone()
        days = int(row["value"]) if row and row["value"] else 90
    except Exception:
        days = 90
    conn.close()
    cleanup_trash(days)


def merge_split_orders(conn):
    """把同一个订单号下的多行商品合成一行（商家按订单开一张票）。

    只合并完全没动过的订单（未配票、未进批次），已经在流程里的不碰。
    """
    merged = 0
    groups = conn.execute(
        "SELECT order_no, COUNT(*) c FROM order_lines GROUP BY order_no HAVING c>1").fetchall()
    for g in groups:
        rows = conn.execute("SELECT * FROM order_lines WHERE order_no=? ORDER BY id",
                            (g["order_no"],)).fetchall()
        if any((r["state"] or "") != "open" or r["invoice_id"] or r["batch_id"] for r in rows):
            continue
        keep = rows[0]
        paid = round(sum((r["paid"] or 0) for r in rows), 2)
        freight = round(sum((r["freight"] or 0) for r in rows), 2)
        adj = round(sum((r["adj"] or 0) for r in rows), 2)
        tax = round(sum((r["tax_diff"] or 0) for r in rows), 2)
        qty = round(sum((r["qty"] or 0) for r in rows), 3) or 1
        items = []
        for r in rows:
            raw = r["items_json"] or ""
            if raw:
                try:
                    items.extend(json.loads(raw))
                    continue
                except Exception:
                    pass
            items.append({"item": r["item"], "spec": r["spec"], "qty": r["qty"],
                          "unit": r["unit_price"], "paid": r["paid"]})
        specs, seen = [], set()
        for it in items:
            s = (it.get("spec") or "").strip()
            if s and s not in seen:
                seen.add(s)
                specs.append(s)
        spec = " / ".join(specs[:4]) + ("…" if len(specs) > 4 else "")
        item = keep["item"] if len(rows) == 1 else "%s 等 %d 项" % (keep["item"], len(rows))
        conn.execute(
            "UPDATE order_lines SET item=?, spec=?, qty=?, unit_price=?, paid=?, freight=?, adj=?,"
            " tax_diff=?, invoice_amount=COALESCE(invoice_amount, ?), items_json=? WHERE id=?",
            (item, spec, qty, round(paid / qty, 2) if qty else keep["unit_price"], paid,
             freight, adj, tax, keep["invoice_amount"], json.dumps(items, ensure_ascii=False), keep["id"]))
        for r in rows[1:]:
            conn.execute("DELETE FROM order_lines WHERE id=?", (r["id"],))
        merged += 1
    return merged


def cleanup_trash(days=90):
    """回收站按天数清理：超过 days 天的整份删掉。返回删掉的条目数。"""
    root = DIRS["trash"]
    if not os.path.isdir(root) or days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    n = 0
    for name in os.listdir(root):
        p = os.path.join(root, name)
        try:
            if os.path.getmtime(p) >= cutoff:
                continue
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                os.remove(p)
            n += 1
        except Exception:
            pass
    return n


def remove_empty_dirs(root):
    """把挪空了的月份/批次文件夹顺手删掉。"""
    if not os.path.isdir(root):
        return 0
    removed = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if os.path.abspath(dirpath) == os.path.abspath(root):
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
                removed += 1
        except OSError:
            pass
    return removed


def get_settings(conn=None):
    own = conn is None
    conn = conn or connect()
    rows = conn.execute("SELECT key,value FROM settings").fetchall()
    data = {r["key"]: r["value"] for r in rows}
    if own:
        conn.close()
    return data


def set_setting(key, value, conn=None):
    own = conn is None
    conn = conn or connect()
    conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))
    conn.commit()
    if own:
        conn.close()


def log_event(conn, action, detail=None):
    conn.execute("INSERT INTO events(ts,action,detail) VALUES(?,?,?)",
                 (now(), action, json.dumps(detail, ensure_ascii=False) if detail is not None else None))


def add_batch(conn, batch_id, date, acct, note, pay, inv_total, freight, adj, checks):
    conn.execute(
        "INSERT INTO batches(id,date,acct,status,pay,inv_total,freight,adj,note,created_at,dir)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (batch_id, date, acct, "待打印签字", pay, inv_total, freight, adj, note, now(), batch_id))
    for i, (key, label) in enumerate(STEP_DEFS):
        conn.execute("INSERT INTO batch_steps(batch_id,key,seq,label,done,done_at) VALUES(?,?,?,?,?,?)",
                     (batch_id, key, i, label, 1 if key == "create" else 0,
                      now() if key == "create" else None))
    for c in checks:
        conn.execute("INSERT INTO batch_checks(batch_id,key,label,hint,done,stage) VALUES(?,?,?,?,0,?)",
                     (batch_id, c["key"], c["label"], c.get("hint", ""), c.get("stage", "supp")))


def batch_dict(conn, row):
    b = dict(row)
    b["steps"] = [dict(r) for r in conn.execute(
        "SELECT key,seq,label,done,done_at FROM batch_steps WHERE batch_id=? ORDER BY seq", (b["id"],))]
    for s in b["steps"]:
        s["done"] = bool(s["done"])
        s["date"] = (s["done_at"] or "")[5:16] if s["done"] else ""
    b["checks"] = [dict(r) for r in conn.execute(
        "SELECT key,label,hint,done,uploaded,stage FROM batch_checks WHERE batch_id=? ORDER BY id", (b["id"],))]
    for c in b["checks"]:
        c["done"] = bool(c["done"])
        c["stage"] = c.get("stage") or "supp"
    b["attachments"] = [dict(r) for r in conn.execute(
        "SELECT id,name,path,size,kind FROM attachments WHERE batch_id=? ORDER BY id", (b["id"],))]
    flows = [r["flow"] for r in conn.execute(
        "SELECT DISTINCT flow FROM invoices WHERE batch_id=?", (b["id"],))]
    order = {"普通": 0, "低耐值": 1, "固定审批": 2}
    b["flows"] = sorted([f for f in flows if f], key=lambda x: order.get(x, 9)) or ["普通"]
    b["count"] = conn.execute("SELECT COUNT(*) c FROM invoices WHERE batch_id=?", (b["id"],)).fetchone()["c"]
    b["diff"] = round((b["inv_total"] or 0) - (b["pay"] or 0), 2)
    return b









