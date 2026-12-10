"""生成演示数据：三个群、约 700 条消息，故意夹带重复、撤回与系统噪音。

用途有两个：
  1. 你本地跑起来立刻能看到真实效果，不用先接自己的数据；
  2. 它是去重与清洗的回归测试样本——正常导入两遍，条数不应该变。
"""

from __future__ import annotations

import csv
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

SEED = 20261207

AI_SENDERS = ["陈默", "林一", "周舟", "阿May", "大熊", "Kevin"]
AI_LINES = [
    "这个模型的上下文窗口到底多大，官方文档写得含糊",
    "我测了一下，128k 实际可用大概 90k 就开始掉质量了",
    "有没有人试过把会议纪要直接丢进去做摘要？效果比预期好",
    "成本算下来比之前那套方案便宜一半",
    "刚看了篇文章，说 RAG 的瓶颈其实在切分策略 https://example.com/posts/rag-chunking",
    "同意，切分不对，召回再准也白搭",
    "我们上周把知识库重切了一遍，召回率从 61% 提到 84%",
    "这个数字有点夸张了吧，怎么评估的？",
    "人工标了 200 条做基准，同一套问题跑两版",
    "那挺扎实的，能发一下评测集吗",
    "整理了一份对比表，稍后传到群文件",
    "报名参加下周三的分享会，主题是多模态检索",
    "报名接龙：1.陈默 2.林一 3.周舟",
    "4.阿May 5.大熊",
    "我把上次讨论的结论写成文档了，链接在这里 https://example.com/docs/summary-1203",
    "这个报价是不是有点高？我们预算只有 8 万",
    "8 万只能做一期，二期得另外算",
    "先做 MVP 吧，跑通了再谈二期",
    "有个坑提醒一下：他们的 SDK 在 Windows 上要额外装 VC 运行库",
    "收到，我记一下",
    "明天下午三点开会，会议室 A302，别迟到",
    "刚才谁说要那个数据集来着",
    "[图片]",
    "这个截图里第三行是什么字体，挺好看的",
    "上次那个供应商的联系方式谁有",
    "我私发你",
    "结论定了：先用开源方案，预算控制在 5 万以内",
    "好的",
    "辛苦",
]

COMM_SENDERS = ["王阿姨", "3-2-501", "老李", "物业小张", "团购团长", "5-1-302"]
COMM_LINES = [
    "物业通知：本周六上午 9 点至 11 点停水检修，请提前蓄水",
    "收到，谢谢",
    "电梯又坏了，二单元的，已经第三天了",
    "已经报修了，师傅明天上午来",
    "团购赣南脐橙，10 斤装 39.9，今晚 8 点截单",
    "接龙：1. 王阿姨 2 箱",
    "2. 老李 1 箱",
    "3. 3-2-501 2 箱",
    "4. 5-1-302 1 箱",
    "还能加吗？我来一箱",
    "可以，接着报",
    "有谁知道附近哪里修自行车",
    "小区门口往东走两百米那家可以",
    "孩子放学没人接，有没有邻居帮忙看一下",
    "我顺路，可以帮你带到 6 点",
    "太感谢了",
    "提醒一下，明天垃圾清运时间改成下午 4 点",
    "咱们单元的门禁卡又失效了",
    "去物业重新录一下就行，带身份证",
    "[图片]",
    "这是新装的充电桩位置图，地下车库 B 区",
    "充电多少钱一度",
    "1.2 元，比外面便宜",
]

BOOK_SENDERS = ["苏老师", "小满", "阿禾", "程程"]
BOOK_LINES = [
    "这周读《置身事内》，重点看第四章和第五章",
    "第四章讲土地财政那段，我看了两遍才理清楚",
    "作者把很复杂的东西讲得很克制，这点难得",
    "有个疑问：地方债的规模到底是怎么统计的",
    "口径不一样，有显性有隐性，书里给了个折算思路",
    "下周四晚上八点线上聊，腾讯会议链接我发群里",
    "上次的读书笔记我整理成文档了，需要的说一声",
    "我要一份，谢谢",
    "我也要",
    "这书里有个观点我不太同意，说地方政府像公司",
    "这个比喻主要是为了讲激励结构，不是严格意义的组织类比",
    "有道理，是我读窄了",
    "推荐一本延伸阅读：《大国大城》",
    "已加书单",
    "周末有人去书店吗，一起去",
    "我周六下午有空",
    "那就周六下午两点，老地方",
]


def _ts(base: datetime, minutes: int) -> int:
    return int((base + timedelta(minutes=minutes)).replace(tzinfo=timezone.utc).timestamp())


def build_group(name: str, senders: list[str], lines: list[str], count: int,
                base: datetime, rng: random.Random) -> list[dict]:
    out: list[dict] = []
    t = 0
    for i in range(count):
        sender = rng.choice(senders)
        text = rng.choice(lines)
        t += rng.randint(1, 55)
        out.append({
            "chat_key": f"chat:{name}",
            "chat_name": name,
            "sender_key": f"user:{sender}",
            "sender_name": sender,
            "sent_at": _ts(base, t),
            "text": text,
            "server_id": f"{name}-{i:05d}",
        })
        if rng.random() < 0.06:
            t += 1
            out.append({
                "chat_key": f"chat:{name}", "chat_name": name,
                "sender_key": "system", "sender_name": "系统消息",
                "sent_at": _ts(base, t),
                "text": rng.choice([
                    "老李 邀请 新邻居 加入了群聊",
                    "团购团长 撤回了一条消息",
                    "物业小张 修改群名为“阳光小区业主群(2)”",
                    "王阿姨 拍了拍 老李",
                ]),
                "server_id": f"{name}-sys-{i:05d}",
            })
    return out


def inject_duplicates(msgs: list[dict], rng: random.Random) -> list[dict]:
    """故意制造两类重复：
    - 同 server_id 完全重复（应被唯一键静默合并）
    - 内容相同但 server_id 不同（应标记「疑似重复」且保留）
    """
    extra: list[dict] = []
    picks = rng.sample(range(len(msgs)), min(6, len(msgs)))
    for idx in picks:
        src = dict(msgs[idx])
        extra.append(src)  # 完全重复
    for idx in rng.sample(range(len(msgs)), min(3, len(msgs))):
        src = dict(msgs[idx])
        src["server_id"] = src["server_id"] + "-fw"  # 转发副本
        extra.append(src)
    return extra


def main(out_dir: str | Path = "sample") -> Path:
    rng = random.Random(SEED)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*"):
        if old.is_file():
            old.unlink()

    base = datetime(2026, 12, 1, 9, 0)

    ai = build_group("AI 产品交流群", AI_SENDERS, AI_LINES, 320, base, rng)
    comm = build_group("阳光小区业主群", COMM_SENDERS, COMM_LINES, 240, base, rng)
    book = build_group("周四读书会", BOOK_SENDERS, BOOK_LINES, 160, base, rng)

    ai += inject_duplicates(ai, rng)
    comm += inject_duplicates(comm, rng)

    # 1) JSONL —— 一条消息一行，带完整字段
    with (out / "AI产品交流群.jsonl").open("w", encoding="utf-8") as f:
        for m in ai:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")

    # 2) CSV —— 时间/发言人/内容 三列，中文表头
    with (out / "阳光小区业主群.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["时间", "发言人", "内容"])
        for m in sorted(comm, key=lambda x: x["sent_at"]):
            dt = datetime.fromtimestamp(m["sent_at"], tz=timezone.utc).astimezone()
            w.writerow([dt.strftime("%Y-%m-%d %H:%M"), m["sender_name"], m["text"]])

    # 3) TXT —— 逐行 `[时间] 发言人: 内容`，文件名即群名
    with (out / "周四读书会.txt").open("w", encoding="utf-8") as f:
        for m in book:
            dt = datetime.fromtimestamp(m["sent_at"], tz=timezone.utc).astimezone()
            f.write(f"[{dt.strftime('%Y-%m-%d %H:%M')}] {m['sender_name']}: {m['text']}\n")

    total = len(ai) + len(comm) + len(book)
    print(f"已生成 {total} 条演示消息 → {out.resolve()}")
    print("  AI产品交流群.jsonl / 阳光小区业主群.csv / 周四读书会.txt")
    return out


if __name__ == "__main__":
    main()
