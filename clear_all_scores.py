# -*- coding: utf-8 -*-
"""清空主存档里的所有成绩（highscores 只留 N 条，history 清零）。

存档里成绩是连续序列化的一段：
    [i32 条数][每条: u8 + 歌名字符串 + 99 字节载荷]   ← GameResultsV4.highscores
    [u8 0x02][i32 长度][长度 × 96 字节][i32 已用条数]  ← history（定长 1024 槽）
所以删成绩只能**结构性删除**（把字节抠掉、条数改写），不能只把条数改成 0
—— 否则后面的 history 会和空隙错位。

history 是定长数组，只把「已用条数」置 0 并清空槽即可，后面的分区不移动。

    python clear_all_scores.py            # 全删，只留 1 条分数最低的
    python clear_all_scores.py --keep 0   # 连那条也删（空数组，未实测）
    python clear_all_scores.py --dry      # 只报告

写之前自动备份成 `<存档>.bak-<时间戳>`。**游戏必须已退出**（退出时会重写存档）。
"""
import argparse
import datetime
import struct
import sys
from pathlib import Path

import savefile


def spans_of(data, recs):
    out = []
    for name, pay in recs:
        start = pay - (1 + 8 + len(name))
        out.append((start, pay + savefile.RECORD_PAYLOAD, name, pay))
    return out


def main():
    ap = argparse.ArgumentParser(description="清空存档里的所有成绩")
    ap.add_argument("--save", help="存档路径（默认自动找）")
    ap.add_argument("--keep", type=int, default=1, help="保留几条最好成绩（默认 1）")
    ap.add_argument("--dry", action="store_true", help="只打印，不写文件")
    args = ap.parse_args()

    path = savefile.find_save(args.save)
    if path is None:
        print("找不到存档；用 --save 指定路径")
        return 1

    data = path.read_bytes()
    found = savefile.find_records(data)
    if not found:
        print("没有定位到成绩记录数组")
        return 1
    count_at, recs = found
    total = len(recs)
    spans = spans_of(data, recs)

    for i in range(1, len(spans)):
        if spans[i][0] != spans[i - 1][1]:
            print(f"记录数组不连续（第 {i} 条），放弃")
            return 1

    hist = savefile.find_history(data)
    if hist is None:
        print("没有定位到 history 数组，放弃")
        return 1
    hstart, hlen, hused = hist
    tail_at = spans[-1][1]  # 最后一条记录之后就是 history 的 0x02 字节
    if hstart != tail_at + 5:
        print(f"history 位置对不上（{hstart:#x} vs {tail_at + 5:#x}），放弃")
        return 1

    # 选保留：分数最低的 keep 条
    scores = [struct.unpack_from("<q", data, pay + 0x53)[0] for _s, _e, _n, pay in spans]
    keep_idx = sorted(sorted(range(total), key=lambda i: scores[i])[:max(0, args.keep)])
    keep_names = [spans[i][2] for i in keep_idx]
    removed = sum(e - s for i, (s, e, _n, _p) in enumerate(spans) if i not in keep_idx)

    print(f"存档: {path}（{len(data)} 字节）")
    print(f"最好成绩 {total} 条 → 保留 {len(keep_idx)} 条"
          + (f"（{'、'.join(keep_names)}）" if keep_names else ""))
    print(f"history {hlen} 槽，已用 {hused} 条 → 0 条")
    print(f"要抠掉 {total - len(keep_idx)} 条记录，文件缩短 {removed} 字节")

    if args.dry:
        print("--dry：没有写文件")
        return 0

    # 重建：条数 + 保留的记录 + history 起的全部剩余字节
    out = bytearray(data[:count_at + 4])
    for i in keep_idx:
        s, e, _n, _p = spans[i]
        out += data[s:e]
    prefix_len = len(out)
    out += data[tail_at:]
    new_hstart = prefix_len + 5
    if out[prefix_len] != 0x02:
        print("拼接后 history 头字节不是 0x02，放弃")
        return 1

    struct.pack_into("<i", out, count_at, len(keep_idx))

    # history：已用条数置 0，槽全部清零
    for k in range(hlen):
        o = new_hstart + k * savefile.HISTORY_RECORD
        out[o:o + savefile.HISTORY_RECORD] = b"\x00" * savefile.HISTORY_RECORD
    struct.pack_into("<i", out, new_hstart + hlen * savefile.HISTORY_RECORD, 0)

    # --- 校验 ---
    if len(out) != len(data) - removed:
        print("长度校验失败，放弃")
        return 1
    if struct.unpack_from("<i", out, count_at)[0] != len(keep_idx):
        print("条数校验失败，放弃")
        return 1
    for i in keep_idx:
        old_pay = spans[i][3]
        old_score = struct.unpack_from("<q", data, old_pay + 0x53)[0]
        off = count_at + 4 + sum(spans[j][1] - spans[j][0] for j in keep_idx if j < i)
        got = savefile._element_at(bytes(out), off)
        if not got or got[0] != spans[i][2]:
            print(f"保留的第 {i} 条记录校验失败，放弃")
            return 1
        if struct.unpack_from("<q", out, got[1] + 0x53)[0] != old_score:
            print(f"保留的第 {i} 条分数校验失败，放弃")
            return 1
    if struct.unpack_from("<i", out, new_hstart - 4)[0] != hlen:
        print("history 长度校验失败，放弃")
        return 1
    if struct.unpack_from("<i", out, new_hstart + hlen * savefile.HISTORY_RECORD)[0] != 0:
        print("history 已用条数校验失败，放弃")
        return 1
    # history 之后的分区必须逐字节一致（只是整体前移）
    # count 字段之后才是下一个分区（count 本身已被改写）
    after = new_hstart + hlen * savefile.HISTORY_RECORD + 4
    if bytes(out[after:]) != data[hstart + hlen * savefile.HISTORY_RECORD + 4:]:
        print("后续分区内容校验失败，放弃")
        return 1

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(path.name + f".bak-{stamp}")
    backup.write_bytes(data)
    path.write_bytes(bytes(out))

    print(f"已清空：最好成绩 {total} → {len(keep_idx)} 条，history {hused} → 0 条，"
          f"文件 {len(data)} → {len(out)} 字节")
    print(f"备份: {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
