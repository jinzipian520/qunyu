"""打包版 PDF 渲染自检：确认 PyMuPDF 真的进了 exe，不是"能启动但一点预览就崩"。

    python tools/smoke_pdf.py

流程：起 dist/群语.exe → 找到端口 → 拿一个真实 PDF 附件 → 请求 /api/files/pdf
→ 校验返回的是 PNG 且带页数头 → /api/shutdown 收尾。
"""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "群语.exe")
DB = os.path.join(ROOT, "dist", "data", "qunyu.db")
TOKEN = "smokepdf-3c71"


def pick_pdf():
    con = sqlite3.connect(DB)
    try:
        for aid, fn, lp in con.execute(
                "SELECT id, filename, local_path FROM attachment "
                "WHERE local_path IS NOT NULL AND local_path LIKE '%.pdf'"):
            if lp and os.path.exists(lp):
                return aid, fn
    finally:
        con.close()
    return None, None


def get(port, path, timeout=60):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read()


def find_port():
    for port in range(8765, 8800):
        try:
            st, _, _ = get(port, "/api/stats", timeout=1.5)
            if st == 200:
                return port
        except Exception:
            continue
    return None


def main():
    aid, fn = pick_pdf()
    if not aid:
        print("跳过：dist 库里没有可读的 PDF")
        return 0
    print(f"样本 PDF：#{aid} {fn}")

    env = dict(os.environ, QUNYU_TOKEN=TOKEN)
    proc = subprocess.Popen([EXE], cwd=os.path.dirname(EXE), env=env)
    try:
        port = None
        for _ in range(60):
            port = find_port()
            if port:
                break
            time.sleep(0.5)
        assert port, "服务没起来"
        print("端口", port)

        st, hdrs, body = get(port, f"/api/files/pdf?id={aid}&page=1&w=900")
        print("状态", st, "字节", len(body), "页数", hdrs.get("X-Pdf-Pages"))
        assert st == 200, f"渲染失败：{body[:200]!r}"
        assert body[:8] == b"\x89PNG\r\n\x1a\n", "返回的不是 PNG"
        assert int(hdrs.get("X-Pdf-Pages") or 0) >= 1, "页数头不对"
        print("PNG 头正确，页数", hdrs.get("X-Pdf-Pages"))

        # 再验一次"能不能数出页数"：describe 里 render=image 的前提就是
        # pdf_pages() 跑通了，也就是 exe 内确实有 PyMuPDF，而不是只留了张空壳。
        st2, _, b2 = get(port, "/api/files/preview?id=%d" % aid)
        d = json.loads(b2)
        print("preview kind", d.get("kind"), "pages", d.get("pages"),
              "render", d.get("render"))
        assert d.get("kind") == "pdf", d.get("kind")
        assert d.get("render") == "image", "没认出渲染器，PDF 预览会退化成 iframe"
        print("OK")
        return 0
    finally:
        try:
            get(port, "/api/shutdown", timeout=5)
        except Exception:
            pass
        # 按进程树收尾：onefile 的引导进程死了，应用子进程会活着占住端口
        from _prockill import stop
        if not stop(proc):
            print("警告：exe 没停干净，检查一下进程")


if __name__ == "__main__":
    sys.exit(main())
