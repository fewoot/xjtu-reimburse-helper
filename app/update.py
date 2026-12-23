# -*- coding: utf-8 -*-
"""检查 GitHub Releases、下载新版、交给 _updater.py 替换重启。"""
import json
import os
import ssl
import re
import shutil
import subprocess
import sys
import time
import urllib.request

APP_VERSION = "0.4.7"
GITHUB_API = "https://api.github.com/repos/%s/releases/latest"
UA = {"User-Agent": "xjtu-reimburse-helper", "Accept": "application/vnd.github+json"}


def norm(ver):
    """把 v0.3.0 / 0.3 / 0.3.0-beta 变成可比较的元组。"""
    parts = re.findall(r"\d+", str(ver or ""))
    if not parts:
        return (0,)
    return tuple(int(x) for x in parts[:4])


def is_newer(latest, current=APP_VERSION):
    return norm(latest) > norm(current)


def _ssl_context():
    """信任 Windows 证书库：VPN/代理做了 HTTPS 拦截时，系统信任的根证书也能用。"""
    ctx = ssl.create_default_context()
    try:
        for store in ("ROOT", "CA"):
            for cert, enc, _trust in ssl.enum_certificates(store):
                if enc == "x509_asn":
                    try:
                        ctx.load_verify_locations(cadata=cert)
                    except Exception:
                        pass
    except Exception:
        pass
    return ctx


def _clean_proxy(proxy):
    p = str(proxy or "").strip()
    if not p:
        return ""
    if "://" in p:
        p = p.split("://", 1)[1]
    p = p.strip().strip("/")
    if p.isdigit():
        p = "127.0.0.1:" + p
    return "http://" + p


def _opener(proxy="", insecure=False):
    handlers = []
    if proxy:
        p = _clean_proxy(proxy)
        if p:
            handlers.append(urllib.request.ProxyHandler({"http": p, "https": p}))
    ctx = _ssl_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


def _get_json(url, timeout=8, proxy="", insecure=False):
    req = urllib.request.Request(url, headers=UA)
    with _opener(proxy, insecure).open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def check(repo, timeout=8, proxy=""):
    repo = (repo or "").strip().strip("/")
    if "/" not in repo:
        return {"ok": False, "error": "还没填仓库地址（格式：用户名/仓库名）"}
    insecure = False
    try:
        data = _get_json(GITHUB_API % repo, timeout, proxy)
    except Exception as e:
        if isinstance(e, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(e):
            # VPN 做 HTTPS 拦截、证书不被 Python 认可：退回不校验，只用于更新检查
            try:
                data = _get_json(GITHUB_API % repo, timeout, proxy, insecure=True)
                insecure = True
            except Exception as e2:
                hint = "（已走代理 %s）" % proxy if proxy else "（可以填代理端口再试）"
                return {"ok": False, "error": "连不上 GitHub：%s %s" % (e2, hint)}
        else:
            hint = "（已走代理 %s）" % proxy if proxy else "（可以填代理端口再试）"
            return {"ok": False, "error": "连不上 GitHub：%s %s" % (e, hint)}

    tag = data.get("tag_name") or data.get("name") or ""
    assets = [a for a in (data.get("assets") or []) if str(a.get("name", "")).lower().endswith(".zip")]
    asset = None
    for a in assets:
        n = a["name"].lower()
        if "xjtu" in n or "helper" in n:
            asset = a
            break
    if asset is None and assets:
        asset = assets[0]

    if asset:
        url = asset.get("browser_download_url")
        name = asset.get("name", "")
    else:
        # 没有附件就下这个 tag 的源码包
        url = "https://codeload.github.com/%s/zip/refs/tags/%s" % (repo, tag)
        name = "%s.zip" % (tag or "latest")

    return {
        "ok": True,
        "repo": repo,
        "latest": tag,
        "current": APP_VERSION,
        "has_update": is_newer(tag),
        "notes": (data.get("body") or "")[:2000],
        "insecure": insecure,
        "html_url": data.get("html_url") or "https://github.com/%s/releases" % repo,
        "download_url": url,
        "asset_name": name,
    }


def pending_dir(work):
    return os.path.join(work, "08_数据", "更新")


def pending_paths(work):
    d = pending_dir(work)
    return d, os.path.join(d, "pending.json"), os.path.join(d, "package.zip")


def read_pending(work):
    d, meta, pkg = pending_paths(work)
    if not (os.path.isfile(meta) and os.path.isfile(pkg)):
        return None
    try:
        with open(meta, "r", encoding="utf-8") as f:
            info = json.load(f)
        return info
    except Exception:
        return None


def clear_pending(work):
    d, meta, pkg = pending_paths(work)
    for p in (meta, pkg):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass


def download(info, work, timeout=120, proxy=""):
    _, meta, pkg = pending_paths(work)
    os.makedirs(pending_dir(work), exist_ok=True)
    req = urllib.request.Request(info["download_url"], headers={"User-Agent": UA["User-Agent"]})
    tmp = pkg + ".part"
    with _opener(proxy, bool(info.get("insecure"))).open(req, timeout=timeout) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    if os.path.getsize(tmp) < 1024:
        os.remove(tmp)
        raise IOError("下载的文件太小，可能不是压缩包")
    os.replace(tmp, pkg)
    saved = dict(info, downloaded_at=time.strftime("%Y-%m-%d %H:%M:%S"), attempts=0)
    with open(meta, "w", encoding="utf-8") as f:
        json.dump(saved, f, ensure_ascii=False, indent=2)
    return saved


def spawn_updater(app_root, port):
    """把 _updater.py 复制到临时目录后脱离启动，等本进程退出再替换文件。"""
    if getattr(sys, "frozen", False):
        raise RuntimeError("exe 版请到发布页下载最新压缩包，解压覆盖即可")
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_updater.py")
    tmp_dir = os.path.join(pending_dir(os.path.join(app_root, "工作区")), "run")
    os.makedirs(tmp_dir, exist_ok=True)
    dst = os.path.join(tmp_dir, "_updater.py")
    shutil.copy2(src, dst)

    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.name == "nt" and os.path.isfile(pyw):
        exe = pyw

    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    subprocess.Popen([exe, dst, str(os.getpid()), app_root, str(port)],
                     cwd=app_root, close_fds=True, creationflags=flags,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)




















