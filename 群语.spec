# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（唯一一份，build.py 直接调它）。

为什么用 spec 而不是一堆命令行参数：MuPDF 自带的版面/表格识别模型是
26MB 的 .onnx 数据文件，用命令行没法把它们剔掉，打出来的 exe 会大近一倍。
spec 里可以改 a.datas / a.binaries，所以体积能压回去。

路径全部按本文件位置算，整个目录搬到别的机器也能直接打包。
"""
import os

from PyInstaller.utils.hooks import collect_submodules

ROOT = SPECPATH  # noqa: F821 - PyInstaller 运行时注入

hiddenimports = ['webview.platforms.edgechromium', 'clr']
hiddenimports += collect_submodules('webview')
# PDF 预览要在窗口里渲染成图，必须把 MuPDF 一起打进去
hiddenimports += ['pymupdf']
# 托盘图标走 ctypes，模块本身是纯标准库；显式列出来防止被当成无用代码裁掉
hiddenimports += ['qunyu.tray', 'qunyu.remind']
# 图库只在函数里 `from . import gallery`（延迟导入，避免启动时多读一次表），
# 静态分析看不到，不列出来打包后就报 ModuleNotFoundError。
hiddenimports += ['qunyu.gallery']

a = Analysis(
    [os.path.join(ROOT, 'run_qunyu.py')],
    pathex=[ROOT],
    binaries=[],
    datas=[(os.path.join(ROOT, 'qunyu', 'schema.sql'), 'qunyu'),
           (os.path.join(ROOT, 'qunyu', 'web'), 'qunyu/web'),
           # 图片识别走 PowerShell 调 Windows 自带 OCR（零依赖），脚本要在运行时读；
           # 不进 datas 的话打包后认不出字，而源码运行一切正常——最难查的那种。
           (os.path.join(ROOT, 'qunyu', 'win_ocr.ps1'), 'qunyu'),
           # 窗口/任务栏图标要在运行时读，不是只给 exe 用；不进 datas 的话
           # 打包后 resource('assets/qunyu.ico') 找不到，图标就白设了。
           (os.path.join(ROOT, 'assets', 'qunyu.ico'), 'assets')],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'numpy', 'pytest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

# 去掉 MuPDF 自带的版面/表格识别模型（26MB 的 .onnx）：只用来渲染页面，
# 不跑 OCR/表格结构识别，留着纯属白占体积。
a.datas = [d for d in a.datas if not str(d[0]).lower().endswith('.onnx')]
a.binaries = [b for b in a.binaries if not str(b[0]).lower().endswith('.onnx')]

# PyMuPDF 的 wheel 里还塞了整套 C++ 开发包（mupdf-devel 的头文件与 .lib，
# 近百个文件）和 __pycache__。这些只对“自己编译 MuPDF 扩展”有用，运行时
# 一个字节都不读。过滤掉不影响渲染，纯省体积。
_DEAD = ('mupdf-devel', '__pycache__')


def _keep(entry):
    name = str(entry[0]).replace('\\', '/').lower()
    if any(k in name for k in _DEAD):
        return False
    return not name.endswith(('.h', '.hpp', '.lib', '.pyi'))


a.datas = [d for d in a.datas if _keep(d)]
a.binaries = [b for b in a.binaries if _keep(b)]

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='群语',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[os.path.join(ROOT, 'assets', 'qunyu.ico')],
)
