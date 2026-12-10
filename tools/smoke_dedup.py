"""打包版去重自检：确认接口进包了、统计算得对、列表真的折叠了。

    python tools/smoke_dedup.py

**只读**：不调用 clean。真实数据上的清理由用户自己在界面里点，
这个脚本只负责证明"功能可用、数字自洽"。
"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "群语.exe")
TOKEN = "smokededup-77a1"


def get(port, path, timeout=60):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def find_port():
    for port in range(8765, 8800):
        try:
            get(port, "/api/stats", timeout=1.5)
            return port
        except Exception:
            continue
    return None


def main():
    env = dict(os.environ, QUNYU_TOKEN=TOKEN)
    proc = subprocess.Popen([EXE], cwd=os.path.dirname(EXE), env=env)
    port = None
    try:
        for _ in range(60):
            port = find_port()
            if port:
                break
            time.sleep(0.5)
        assert port, "服务没起来"
        print("端口", port)

        d = get(port, "/api/files/dups")
        s = d["stats"]
        print("统计", s)
        assert "groups" in s and "waste" in s, "缺字段"
        assert s["groups"] > 0, "这个库应该有成组的重复文件"

        # 每组内部必须自洽：waste = 大小 × (实体路径数 - 1)
        for g in d["groups"][:40]:
            want = g["size"] * max(0, g["paths"] - 1)
            assert g["waste"] == want, f"组 {g['md5'][:8]} waste 算错：{g['waste']} != {want}"
            assert len(g["rows"]) == g["count"], "rows 与 count 不一致"
        print(f"校验 {min(40, len(d['groups']))} 组，waste 口径一致")

        # 列表要真的折叠：条数少于总记录数
        lst = get(port, "/api/files?limit=500")
        rows, summ = lst["rows"], lst["summary"]
        merged = sum(r.get("dup_count", 1) - 1 for r in rows)
        print(f"列表 {len(rows)} 条，原始记录 {summ['files']} 条，折叠掉 {merged} 条")
        assert merged > 0, "应该能看到折叠"
        assert any(r.get("dup_count", 1) > 1 for r in rows), "没有带 ×N 的行"
        assert any(r.get("dup_names") for r in rows), "缺 dup_names（搜索要用）"

        # 疑似版本：只提示不合并，所以数量应远小于折叠数
        print(f"疑似版本 {len(d['versions'])} 组")
        print("OK")
        return 0
    finally:
        if port:
            try:
                get(port, "/api/shutdown", timeout=5)
            except Exception:
                pass
        # 必须按进程树收尾：onefile 的引导进程死了，应用子进程会活着占住端口
        from _prockill import port_free, stop
        if not stop(proc):
            print("警告：exe 没停干净，检查一下进程")
        elif port and not port_free(port):
            print("警告：端口 %d 还在监听" % port)


if __name__ == "__main__":
    sys.exit(main())
