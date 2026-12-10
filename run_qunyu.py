"""PyInstaller 入口。

打包时不能让 PyInstaller 直接跑 qunyu/app.py——那样它会被当成 __main__ 脚本，
包内的相对导入（from .config import ...）会失败。用这个外壳导入即可。
"""

from qunyu.app import main

if __name__ == "__main__":
    raise SystemExit(main())
