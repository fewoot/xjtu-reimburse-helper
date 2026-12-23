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

APP_VERSION = "0.4.8"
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
    frozen = bool(getattr(sys, "frozen", False))
    asset = None
    for a in assets:
        n = str(a.get("name", "")).lower()
        if frozen and ("win64" in n or "exe" in n) and "src" not in n:
            asset = a
            break
        if (not frozen) and ("src" in n or "source" in n):
            asset = a
            break
    if asset is None:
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
        if not is_newer(info.get("latest", "")):
            # 已经比当前版本旧或一样：不要提示安装
            clear_pending(work)
            return None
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


PS_EXE_UPDATER = r"""$ErrorActionPreference = 'Stop'
$pid0 = __PID__
$app = __APP__
$zip = __ZIP__
$exeName = __EXE__
$log = __LOG__
function Write-Log([string]$m) {
  try { Add-Content -LiteralPath $log -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m) -Encoding UTF8 } catch {}
}
Write-Log ('更新器启动，等待旧进程 ' + $pid0 + ' 退出')
$tmp = Join-Path $env:TEMP ('reimb_upd_' + [guid]::NewGuid().ToString('N'))
$backup = Join-Path $app ('工作区\08_数据\更新备份_' + (Get-Date -Format 'yyyyMMdd_HHmmss'))
$curExe = Join-Path $app $exeName
$curInt = Join-Path $app '_internal'
try {
  $deadline = (Get-Date).AddSeconds(90)
  while ($true) {
    $p = Get-Process -Id $pid0 -ErrorAction SilentlyContinue
    if (-not $p -or (Get-Date) -gt $deadline) { break }
    Start-Sleep -Milliseconds 400
  }
  Write-Log '旧进程已退出，开始解压更新包'
  Add-Type -AssemblyName System.IO.Compression.FileSystem
  [System.IO.Compression.ZipFile]::ExtractToDirectory($zip, $tmp)
  $cand = Get-ChildItem -LiteralPath $tmp -Recurse -Filter *.exe -ErrorAction SilentlyContinue |
          Where-Object { $_.Directory.Name -notlike '_internal' } | Select-Object -First 1
  if (-not $cand) { throw '压缩包里找不到 exe' }
  $src = $cand.Directory.FullName
  if (-not (Test-Path -LiteralPath (Join-Path $src '_internal'))) { throw '压缩包里缺少 _internal 文件夹' }
  New-Item -ItemType Directory -Path $backup -Force | Out-Null
  if (Test-Path -LiteralPath $curExe) { Move-Item -LiteralPath $curExe -Destination (Join-Path $backup $exeName) -Force }
  if (Test-Path -LiteralPath $curInt) { Move-Item -LiteralPath $curInt -Destination (Join-Path $backup '_internal') -Force }
  Copy-Item -LiteralPath $cand.FullName -Destination $curExe -Force
  Copy-Item -LiteralPath (Join-Path $src '_internal') -Destination $curInt -Recurse -Force
  if (Test-Path -LiteralPath (Join-Path $src '使用说明.txt')) {
    Copy-Item -LiteralPath (Join-Path $src '使用说明.txt') -Destination (Join-Path $app '使用说明.txt') -Force
  }
  Write-Log ('已备份旧版本到 ' + $backup)
  Write-Log '已替换为新版本'
  try {
    Remove-Item -LiteralPath (Join-Path $app '工作区\08_数据\更新\package.zip') -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $app '工作区\08_数据\更新\pending.json') -Force -ErrorAction SilentlyContinue
  } catch {}
} catch {
  Write-Log ('更新失败: ' + $_.Exception.Message)
  try {
    if (Test-Path -LiteralPath (Join-Path $backup $exeName)) { Copy-Item -LiteralPath (Join-Path $backup $exeName) -Destination $curExe -Force }
    if (Test-Path -LiteralPath (Join-Path $backup '_internal')) {
      if (Test-Path -LiteralPath $curInt) { Remove-Item -LiteralPath $curInt -Recurse -Force }
      Copy-Item -LiteralPath (Join-Path $backup '_internal') -Destination $curInt -Recurse -Force
    }
    Write-Log '已还原旧版本'
  } catch { Write-Log ('还原失败: ' + $_.Exception.Message) }
}
try { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue } catch {}
try {
  Write-Log '重新启动程序'
  $env:REIMB_PORT = '__PORT__'
  $np = Start-Process -FilePath $curExe -WorkingDirectory $app -PassThru
  Write-Log ('已启动新进程 pid=' + $np.Id)
  Start-Sleep -Seconds 4
  try { $np.Refresh() } catch {}
  if ($np.HasExited) { Write-Log ('新进程启动后退出，退出码=' + $np.ExitCode) } else { Write-Log '新进程正在运行' }
} catch { Write-Log ('启动失败: ' + $_.Exception.Message) }
"""


def _ps_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


def _spawn_exe_updater(app_root, port):
    """exe 版：写一个 PowerShell 更新脚本，脱离启动，等本进程退出后解压覆盖并重启。"""
    work = os.path.join(app_root, "工作区")
    pkg = pending_paths(work)[2]
    if not os.path.isfile(pkg):
        raise RuntimeError("找不到已下载的更新包")
    tmp_dir = os.path.join(pending_dir(work), "run")
    os.makedirs(tmp_dir, exist_ok=True)
    ps1 = os.path.join(tmp_dir, "update_exe.ps1")
    log = os.path.join(work, "09_日志", "更新.log")
    script = (PS_EXE_UPDATER
              .replace("__PID__", str(os.getpid()))
              .replace("__APP__", _ps_quote(app_root))
              .replace("__ZIP__", _ps_quote(pkg))
              .replace("__EXE__", _ps_quote(os.path.basename(sys.executable)))
              .replace("__LOG__", _ps_quote(log))
              .replace("__PORT__", str(port)))
    with open(ps1, "w", encoding="utf-8-sig") as f:
        f.write(script)
    flags = 0
    if os.name == "nt":
        # 注意：不能加 DETACHED_PROCESS，否则 PowerShell 会直接退出、脚本不执行
        flags = 0x00000200 | 0x08000000  # NEW_GROUP | NO_WINDOW
    subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                      "-WindowStyle", "Hidden", "-File", ps1],
                     cwd=app_root, close_fds=True, creationflags=flags,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def spawn_updater(app_root, port):
    """把 _updater.py 复制到临时目录后脱离启动，等本进程退出再替换文件。"""
    if getattr(sys, "frozen", False):
        return _spawn_exe_updater(app_root, port)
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
























