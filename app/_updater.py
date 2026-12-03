# -*- coding: utf-8 -*-
"""独立更新器：等旧进程退出 → 备份 → 解压覆盖 app/ → 重新启动。

由 app/update.py 复制到临时目录后以独立进程运行，参数：
    _updater.py <旧进程 pid> <程序目录> <端口>
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import webbrowser
import zipfile


def wait_exit(pid, timeout=90):
    if os.name == "nt":
        import ctypes
        SYNCHRONIZE = 0x00100000
        h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if h:
            ctypes.windll.kernel32.WaitForSingleObject(h, timeout * 1000)
            ctypes.windll.kernel32.CloseHandle(h)
            return
    for _ in range(timeout * 10):
        try:
            os.kill(int(pid), 0)
        except OSError:
            return
        time.sleep(0.1)


def find_root(unpacked):
    """在解压目录里找包含 app/server.py 的那一层。"""
    if os.path.isfile(os.path.join(unpacked, "app", "server.py")):
        return unpacked
    for name in os.listdir(unpacked):
        p = os.path.join(unpacked, name)
        if os.path.isdir(p) and os.path.isfile(os.path.join(p, "app", "server.py")):
            return p
    for root, dirs, files in os.walk(unpacked):
        if "server.py" in files and os.path.basename(root) == "app":
            return os.path.dirname(root)
    return None


def log(path, msg):
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def main():
    pid, app_root, port = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    work = os.path.join(app_root, "工作区")
    upd_dir = os.path.join(work, "08_数据", "更新")
    log_path = os.path.join(work, "09_日志", "更新.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    log(log_path, "等待旧进程 %d 退出" % pid)

    wait_exit(pid)
    time.sleep(1.0)

    meta_path = os.path.join(upd_dir, "pending.json")
    pkg_path = os.path.join(upd_dir, "package.zip")
    if not (os.path.isfile(meta_path) and os.path.isfile(pkg_path)):
        log(log_path, "没找到更新包，放弃")
        return 1
    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)

    tmp = tempfile.mkdtemp(prefix="reimb_upd_")
    try:
        with zipfile.ZipFile(pkg_path) as z:
            z.extractall(tmp)
        src = find_root(tmp)
        if not src:
            log(log_path, "压缩包里没有 app/server.py，放弃")
            return 1

        stamp = time.strftime("%Y%m%d_%H%M%S")
        backup = os.path.join(work, "08_数据", "更新备份_%s" % stamp)
        try:
            os.makedirs(backup, exist_ok=True)
            shutil.copytree(os.path.join(app_root, "app"), os.path.join(backup, "app"))
            log(log_path, "已备份旧版本到 %s" % backup)
        except Exception as e:
            log(log_path, "备份失败（继续）：%s" % e)

        new_app = os.path.join(src, "app")
        old_app = os.path.join(app_root, "app")
        shutil.rmtree(old_app, ignore_errors=True)
        shutil.copytree(new_app, old_app)
        for extra in ("启动.vbs", "start.bat", "README.md", "requirements.txt"):
            p = os.path.join(src, extra)
            if os.path.isfile(p):
                try:
                    shutil.copy2(p, os.path.join(app_root, extra))
                except Exception:
                    pass
        log(log_path, "已替换到 %s" % meta.get("latest", "?"))

        # 清理更新包，避免下次启动重复更新
        for p in (meta_path, pkg_path):
            try:
                os.remove(p)
            except Exception:
                pass

        exe = sys.executable
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.name == "nt" and os.path.isfile(pyw):
            exe = pyw
        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200
        subprocess.Popen([exe, os.path.join(app_root, "app", "server.py")],
                         cwd=app_root, close_fds=True, creationflags=flags,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log(log_path, "已重新启动")

        url = "http://127.0.0.1:%s" % port
        for _ in range(60):
            time.sleep(0.5)
            try:
                urllib.request.urlopen(url + "/api/state", timeout=2).read()
                break
            except Exception:
                pass
        try:
            if os.environ.get("REIMB_NO_BROWSER") != "1":
                webbrowser.open(url)
        except Exception:
            pass
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
