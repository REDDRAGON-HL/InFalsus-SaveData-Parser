# -*- coding: utf-8 -*-
"""删除主存档里某一首歌的全部成绩（highscores + history）。

不是把分数改成 0，而是**结构性删除**：
- `highscores` 是「i32 条数 + 每条（曲名 + 99 字节载荷）」紧挨着排的数组，
  删一条就把那段字节抠掉、条数减一，文件变短；
- `history` 是「[0x02][i32 容量][容量 × 96 字节][i32 已用条数]」的定长数组，
  已用记录排在前面；删记录就是把后面的记录往前挪、清空尾部、条数减 N。

匹配优先用 `--song-id`（history 里只有 songId，没有曲名）；
`--name` 只能用于 highscores，history 会按命中记录里的 songId 一起删。

    python delete_song_scores.py --song-id 2          # 删 alamode
    python delete_song_scores.py --song-id 2 --dry    # 只报告，不写

写之前自动备份成 `<存档>.bak-<时间戳>`。**游戏必须已退出**（退出时会重写存档）。
"""
import argparse
import datetime
import struct
import sys

import savefile


def main():
    ap = argparse.ArgumentParser(description="删除某首歌的全部成绩")
    ap.add_argument("--save", help="存档路径（默认自动找）")
    ap.add_argument("--song-id", type=int, help="要删的 songId（可同时清 history）")
    ap.add_argument("--name", action="append", default=[], help="曲名，可重复")
    ap.add_argument("--dry", action="store_true", help="只打印，不写文件")
    args = ap.parse_args()

    if args.song_id is None and not args.name:
        print("至少给 --song-id 或 --name")
        return 1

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

    spans = []
    for name, pay in recs:
        start = pay - (1 + 8 + len(name))
        sid = struct.unpack_from("<H", data, pay)[0]
        spans.append((start, pay + savefile.RECORD_PAYLOAD, name, pay, sid))

    def doomed(span):
        _, _, name, _, sid = span
        if args.song_id is not None and sid == args.song_id:
            return True
        return name in args.name

    targets = [s for s in spans if doomed(s)]
    ids = {args.song_id} if args.song_id is not None else set()
    ids.update(s[4] for s in targets)

    hist = savefile.find_history(data)
    if hist is None:
        print("没有定位到 history 数组")
        return 1
    hstart, hlen, hused = hist
    hist_doomed = [k for k in range(hused)
                   if struct.unpack_from("<H", data, hstart + k * savefile.HISTORY_RECORD)[0] in ids]

    print(f"存档: {path}（{len(data)} 字节）")
    print(f"highscores {total} 条，命中 {len(targets)} 条：")
    for start, end, name, pay, sid in targets:
        score = struct.unpack_from("<q", data, pay + 0x53)[0]
        dif = data[pay + 2]
        print(f"  {name} songId={sid} difficulty={dif} score={score}"
              f"  @{start:#x}..{end:#x}")
    print(f"history {hused}/{hlen} 条，命中 songId {sorted(ids)} 共 {len(hist_doomed)} 条")

    if not targets and not hist_doomed:
        print("没有要删的成绩")
        return 0
    if args.dry:
        print("--dry：没有写文件")
        return 0

    # 记录数组内部必须连续
    for i in range(1, len(spans)):
        if spans[i][0] != spans[i - 1][1]:
            print(f"记录数组不连续（第 {i} 条），放弃")
            return 1

    # --- 重建 highscores ---
    kept = [s for s in spans if s not in targets]
    out = bytearray(data[:count_at + 4])
    for start, end, _n, _p, _sid in kept:
        out += data[start:end]
    struct.pack_into("<i", out, count_at, len(kept))
    old_suffix_at = spans[-1][1]
    out += data[old_suffix_at:]

    # --- 重建 history ---
    new_hist = savefile.find_history(bytes(out))
    if new_hist is None:
        print("写回后定位不到 history，放弃")
        return 1
    nstart, nlen, nused = new_hist
    if nlen != hlen:
        print("history 容量变了，放弃")
        return 1
    survivors = [data[hstart + k * savefile.HISTORY_RECORD:
                      hstart + (k + 1) * savefile.HISTORY_RECORD]
                 for k in range(hused) if k not in set(hist_doomed)]
    for k in range(hlen):
        o = nstart + k * savefile.HISTORY_RECORD
        out[o:o + savefile.HISTORY_RECORD] = survivors[k] if k < len(survivors) else b"\x00" * savefile.HISTORY_RECORD
    struct.pack_into("<i", out, nstart + hlen * savefile.HISTORY_RECORD, len(survivors))

    # --- 校验 ---
    removed = sum(e - s for s, e, _n, _p, _sid in targets)
    if len(out) != len(data) - removed:
        print("长度校验失败，放弃")
        return 1

    check = savefile.find_records(bytes(out))
    if not check or len(check[1]) != len(kept):
        print("写回后 highscores 条数不对，放弃")
        return 1
    for name, pay in check[1]:
        sid = struct.unpack_from("<H", out, pay)[0]
        if sid in ids or name in args.name:
            print(f"写回后 {name} 还在，放弃")
            return 1
    for idx, (start, end, name, pay, sid) in enumerate(kept):
        # 逐条按顺序比对载荷
        new_pay = check[1][idx][1]
        if bytes(out[new_pay:new_pay + savefile.RECORD_PAYLOAD]) != data[pay:pay + savefile.RECORD_PAYLOAD]:
            print(f"保留记录 {name} 载荷变了，放弃")
            return 1

    check_h = savefile.find_history(bytes(out))
    if check_h is None or check_h[1] != hlen or check_h[2] != len(survivors):
        print("写回后 history 头不对，放弃")
        return 1
    ch_start, _, ch_used = check_h
    for k in range(ch_used):
        o = ch_start + k * savefile.HISTORY_RECORD
        if struct.unpack_from("<H", out, o)[0] in ids:
            print("写回后 history 里还有目标 songId，放弃")
            return 1
        if bytes(out[o:o + savefile.HISTORY_RECORD]) != survivors[k]:
            print(f"history 第 {k} 条搬运错了，放弃")
            return 1
    for k in range(ch_used, hlen):
        if any(out[ch_start + k * savefile.HISTORY_RECORD:
                    ch_start + (k + 1) * savefile.HISTORY_RECORD]):
            print("history 尾部没清干净，放弃")
            return 1
    old_tail = hstart + hlen * savefile.HISTORY_RECORD + 4
    new_tail = ch_start + hlen * savefile.HISTORY_RECORD + 4
    if bytes(out[new_tail:]) != data[old_tail:]:
        print("history 之后的分区变了，放弃")
        return 1

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(path.name + f".bak-{stamp}")
    backup.write_bytes(data)
    path.write_bytes(bytes(out))

    print(f"已删除：highscores {total} → {len(kept)} 条，"
          f"history {hused} → {len(survivors)} 条，文件 {len(data)} → {len(out)} 字节")
    print(f"备份: {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
