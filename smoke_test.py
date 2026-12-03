# -*- coding: utf-8 -*-
"""自检脚本：起一个临时实例，验证服务能启动、页面能打开，然后关掉。

不碰真实数据（用临时目录当工作区）。用法：

    python smoke_test.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import shutil
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(ROOT, "app", "server.py")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main():
    if not os.path.isfile(APP):
        print("[FAIL] 找不到 app/server.py，请在仓库根目录运行")
        return 1

    port = free_port()
    work = tempfile.mkdtemp(prefix="reimb_smoke_")
    env = dict(os.environ, REIMB_ROOT=work, REIMB_PORT=str(port),
               REIMB_NO_BROWSER="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, APP], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % port
    ok = True
    try:
        for _ in range(60):
            time.sleep(0.25)
            if proc.poll() is not None:
                break
            try:
                urllib.request.urlopen(base + "/api/state", timeout=2).read()
                break
            except Exception:
                pass
        else:
            pass

        def get_bytes(path):
            with urllib.request.urlopen(base + path, timeout=10) as r:
                return r.read()

        def get(path):
            return get_bytes(path).decode("utf-8", "ignore")

        try:
            st = json.loads(get("/api/state"))
        except Exception as e:
            print("[FAIL] 服务没起来：%s" % e)
            if proc.poll() is not None:
                print(proc.stdout.read().decode("utf-8", "ignore")[-2000:])
            return 1

        print("[OK]   服务已启动：%s" % base)
        if not st.get("ok"):
            print("[FAIL] /api/state 返回异常")
            ok = False

        html = get("/")
        if "YKL西交报销助手" in html:
            print("[OK]   首页可以打开（%d 字节）" % len(html))
        else:
            print("[FAIL] 首页内容不对")
            ok = False

        for path in ("/icon.png", "/rules.png"):
            try:
                data = get_bytes(path)
                if len(data) > 1000:
                    print("[OK]   %s 可访问（%d 字节）" % (path, len(data)))
                else:
                    print("[FAIL] %s 内容太小" % path)
                    ok = False
            except Exception as e:
                print("[FAIL] %s 打不开：%s" % (path, e))
                ok = False

        try:
            req = urllib.request.Request(base + "/api/shutdown", data=b"{}",
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()
            print("[OK]   已请求退出")
        except Exception:
            pass
    finally:
        time.sleep(1)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        shutil.rmtree(work, ignore_errors=True)

    print("\n结果：%s" % ("全部通过" if ok else "有失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
