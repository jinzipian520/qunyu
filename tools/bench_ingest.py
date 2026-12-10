"""把微信群消息全量灌进一个临时库，用来测吞吐与去重是否正常。

    python tools/bench_ingest.py

只读微信库、只写临时库；不动 data/qunyu.db。换机器或换微信版本后，
第一条要跑的就是它——出问题会立刻在"轮 N: 取到 0 条"或异常里暴露。
"""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qunyu.collectors.wechat_msg import WechatMessageCollector
from qunyu.store import Store

st = Store(Path(tempfile.mkdtemp()) / "t.db")
total = 0
cursor = {}
t0 = time.time()
for rnd in range(60):
    c = WechatMessageCollector({"chat_allowlist": [], "batch": 2000,
                                "keys_file": "wechat_keys.json", "_base": "."})
    msgs, cur = c.pull(cursor)
    print(f"轮 {rnd}: 取到 {len(msgs)} 条, 累计 {total}, 用时 {time.time() - t0:.1f}s", flush=True)
    if not msgs:
        break
    ins, mg = st.insert_messages(msgs)
    total += len(msgs)
    cursor = cur

n = st.conn().execute("select count(*) from message").fetchone()[0]
print(f"完成: 拉取 {total}, 入库 {n}, 耗时 {time.time() - t0:.1f}s", flush=True)
