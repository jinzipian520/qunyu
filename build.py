"""一键打包成 Windows exe。

    python build.py

产物：dist/群语.exe（单文件，双击即用，不需要装 Python）

配置全在 `群语.spec` 里，这里只负责调用。走 spec 而不是拼一长串命令行，
是因为要把 MuPDF 自带的 26MB .onnx 模型剔掉——命令行参数做不到这件事，
剔不掉 exe 就白白大一倍。

三个容易踩的点，spec 里都处理了：
  - 页面和 schema.sql 必须作为数据文件打进去，否则运行时读不到；
  - 入口用 run_qunyu.py 外壳，不能让 PyInstaller 直接跑包内模块；
  - webview 的 Windows 后端是动态导入的，要显式声明，否则窗口起不来。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME = "群语"
ICON = ROOT / "assets" / "qunyu.ico"
SPEC = ROOT / f"{NAME}.spec"


def main() -> int:
    if not ICON.exists():
        subprocess.run([sys.executable, str(ROOT / "make_icon.py")], check=True)
    if not SPEC.exists():
        print(f"找不到打包配置：{SPEC}")
        return 1

    dist = ROOT / "dist"
    exe = dist / f"{NAME}.exe"
    # 上一次打包时如果程序正开着，旧 exe 只能改名腾位置（Windows 允许重命名
    # 正在运行的 exe，但不允许删除）。这里顺手把它清掉；还锁着就留着，
    # 下次再清——总比让打包直接失败好。
    stale = dist / f"{NAME}.old.exe"
    if stale.exists():
        try:
            stale.unlink()
        except OSError:
            print(f"（{stale.name} 还在被占用，稍后自动清理）")
    if exe.exists():
        try:
            exe.unlink()
        except OSError:
            try:
                exe.rename(stale)
                print("程序正在运行：旧 exe 已改名为 群语.old.exe，新版照常生成。")
            except OSError as exc:
                print(f"旧 exe 既删不掉也改不了名：{exc}\n先关掉正在运行的群语再打包。")
                return 1

    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(SPEC)]
    print("执行：\n  " + " \\\n  ".join(cmd))
    code = subprocess.run(cmd, cwd=ROOT).returncode
    if code != 0:
        print(f"\n打包失败，退出码 {code}")
        return code

    exe = ROOT / "dist" / f"{NAME}.exe"
    if exe.exists():
        print(f"\n完成：{exe}  ({exe.stat().st_size / 1048576:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
