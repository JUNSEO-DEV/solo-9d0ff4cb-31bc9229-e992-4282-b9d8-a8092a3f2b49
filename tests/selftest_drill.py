#!/usr/bin/env python3
"""重启演练自测：区间运算、快照校验、跨组回收、重叠映射、失败后重试、
重启再退出、百万页区间的开销与正确性、HTTP 路由与持久化。

用法: PYTHONPATH=<flask 所在目录> python3 tests/selftest_drill.py
"""
import io
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import create_app, drill  # noqa: E402

PASS = 0


def check(cond, label):
    global PASS
    assert cond, "FAIL: " + label
    PASS += 1
    print("  ok - " + label)


SAMPLE = """\
cgroup,/a,6000,3000
cgroup,/b,3000,1800
pid,1001,/a
pid,1002,/a
pid,2001,/b
segment,s1
charge,s1,0,3000,/a
map,1001,s1,0,2000
map,1002,s1,1000,3000
segment,s2
charge,s2,0,400,/b
map,2001,s2,0,400
segment,s3
charge,s3,100,1100,/a
map,1001,s3,200,900
"""


def csv_text(header, rows):
    return "\n".join([",".join(header)] +
                     [",".join(str(x) for x in r) for r in rows]) + "\n"


def make_confirmed_memcg_event(client):
    runs = csv_text(["run_no", "boot_id", "pid", "cgroup", "start_ms", "end_ms"],
                    [(1, "B1", 1001, "/a", 0, 9000)])
    events = csv_text(
        ["event_no", "boot_id", "pid", "cgroup", "time_ms", "scope"],
        [(7, "B1", 1001, "/a", 1000, "memcg"),
         (8, "B1", 1001, "/a", 1000, "host")])
    client.post("/import", data={"kind": "runs",
                                 "file": (io.BytesIO(runs.encode()), "r.csv")},
                content_type="multipart/form-data", follow_redirects=True)
    client.post("/import", data={"kind": "events",
                                 "file": (io.BytesIO(events.encode()), "e.csv")},
                content_type="multipart/form-data", follow_redirects=True)
    import sqlite3
    return runs, events


def main():
    print("== 1. 区间运算（并/交/差/长度，端点任意大） ==")
    check(drill.union([(5, 10), (1, 4), (10, 12), (1, 3)]) ==
          [(1, 4), (5, 12)], "union 合并重叠与相邻区间")
    check(drill.union([]) == [], "union 空输入")
    check(drill.intersect([(0, 10), (20, 30)], [(5, 25)]) ==
          [(5, 10), (20, 25)], "intersect 多段交集")
    check(drill.subtract([(0, 100)], [(10, 20), (30, 40), (90, 120)]) ==
          [(0, 10), (20, 30), (40, 90)], "subtract 挖洞（含右端越界）")
    check(drill.subtract([(0, 10), (20, 30)], [(0, 30)]) == [],
          "subtract 全覆盖为空")
    check(drill.length([(0, 2_000_000), (5_000_000, 9_000_001)]) ==
          6_000_001, "length 支持百万级端点")

    print("== 2. 快照解析与校验 ==")
    snap = drill.parse_snapshot(SAMPLE)
    check(set(snap.cgroups) == {"/a", "/b"} and snap.cgroups["/a"] == 6000,
          "解析 cgroup 上限/其他占用")
    check(snap.pids == {1001: "/a", 1002: "/a", 2001: "/b"},
          "解析 PID 所在组")
    check(snap.charges["s1"] == [(0, 3000, "/a")], "解析计费区间与计费组")
    bad_overlap = SAMPLE + "charge,s1,2500,3100,/a\n"
    try:
        drill.parse_snapshot(bad_overlap)
        check(False, "同段计费区间重叠应被拒绝")
    except drill.DrillError:
        check(True, "同段计费区间重叠被拒绝")
    bad_map = SAMPLE + "map,1001,s3,900,1200\n"
    try:
        drill.parse_snapshot(bad_map)
        check(False, "映射超出已计费范围应被拒绝")
    except drill.DrillError:
        check(True, "映射超出已计费范围被拒绝")
    try:
        drill.parse_snapshot("cgroup,/a,10,1\npid,1,/nope\n")
        check(False, "PID 所在组未定义应被拒绝")
    except drill.DrillError:
        check(True, "PID 所在组未定义被拒绝")
    try:
        drill.parse_snapshot("cgroup,/a,10,1\npid,1,/a\nsegment,s\n"
                             "charge,s,0,5,/other\n")
        check(False, "计费组未定义应被拒绝")
    except drill.DrillError:
        check(True, "计费组未定义被拒绝")

    print("== 3. 初始模拟：余量与持有者 ==")
    all_pids = set(snap.pids)
    v0 = drill.simulate(snap, all_pids, {})
    # /a: other 3000 + s1 3000 + s3 700 = 6700；/b: 1800 + s2 400 = 2200
    check(v0["groups"]["/a"]["used"] == 6700
          and v0["groups"]["/a"]["free"] == -700, "/a 初始已用 6700、余量 -700")
    check(v0["groups"]["/b"]["used"] == 2200
          and v0["groups"]["/b"]["free"] == 800, "/b 初始已用 2200、余量 800")
    check(drill.holders_in_view(v0, "s1", (0, 3000)) == [1001, 1002],
          "s1 计费区间由 1001、1002 共同持有")
    check(drill.holders_in_view(v0, "s2", (0, 400)) == [2001],
          "s2 由 2001 持有（计费组 /b，但持有者在 /a）")

    print("== 4. 重叠映射：退出其中一个 PID 不释放共享页 ==")
    v1 = drill.simulate(snap, all_pids - {1001}, {})
    # s1 仍被 1002 持有 [1000,3000) -> 2000 页；s3 失去唯一映射 -> 归还 /a 700 页
    check(v1["groups"]["/a"]["shared_used"] == 2000,
          "退出 1001 后 s1 重叠部分仍计费 2000 页")
    check(drill.holders_in_view(v1, "s1", (0, 3000)) == [1002],
          "s1 剩余持有者仅 1002")
    check(v1["groups"]["/a"]["used"] == 3000 + 2000
          and v1["groups"]["/a"]["free"] == 1000,
          "/a 仅因 s3 失去最后映射而腾出 700 页（余量 -700 -> 1000）")
    check(v1["pids"][1001]["alive"] is False and v1["pids"][1002]["alive"],
          "1001 已退出、1002 仍存活")

    print("== 5. 跨组回收：杀掉 /a 的进程，归还的是 /b 的页 ==")
    v2 = drill.simulate(snap, {1001, 1002}, {})  # 只退出 2001
    check(v2["groups"]["/b"]["shared_used"] == 0
          and v2["groups"]["/b"]["free"] == 1200,
          "退出 2001（位于 /a）后 s2 的 400 页归还原计费组 /b（800 -> 1200）")
    check(v2["groups"]["/a"]["used"] == 6700,
          "/a 余量不变：杀的进程不在本组计费，共享页也不计费在 /a")
    check(drill.holders_in_view(v2, "s2", (0, 400)) == [],
          "s2 已无持有者")

    print("== 6. 重启：余量不足保持退出，重试成功；再退出归还私有页 ==")
    # 接着场景 5：2001 已退出，其退出前所在组为 /b，当前余量 1200
    try:
        drill.simulate(snap, {1001, 1002}, {2001: 1})  # 2001 不在 alive 却带私有页
        check(False, "私有页只应记在存活 PID 上（由路由保证状态一致）")
    except drill.DrillError:
        check(True, "未知/不一致状态由调用方约束")
    # 6a. 需求 1500 > 余量 1200 -> 拒绝，状态不变
    v_deny = drill.simulate(snap, {1001, 1002}, {})
    check(1500 > v_deny["groups"]["/b"]["free"], "拒绝前提：1500 > /b 余量 1200")
    # 6b. 需求 1200 <= 余量 -> 成功，只计新私有页，不重建共享映射
    v_ok = drill.simulate(snap, {1001, 1002, 2001}, {2001: 1200})
    check(v_ok["pids"][2001]["alive"] and v_ok["pids"][2001]["mapped"] == {},
          "重启成功且不带共享映射")
    check(v_ok["groups"]["/b"]["shared_used"] == 0
          and v_ok["groups"]["/b"]["private_used"] == 1200
          and v_ok["groups"]["/b"]["free"] == 0,
          "/b 仅新计 1200 私有页，s2 的 400 页不重新计费")
    # 6c. 重启后的 2001 再次退出：只归还私有页
    v_exit2 = drill.simulate(snap, {1001, 1002}, {})
    check(v_exit2["groups"]["/b"]["private_used"] == 0
          and v_exit2["groups"]["/b"]["free"] == 1200,
          "再次退出后私有页归还，余量恢复 1200")
    # 6d. 改小页数重试（1000 页）成功
    v_retry = drill.simulate(snap, {1001, 1002, 2001}, {2001: 1000})
    check(v_retry["groups"]["/b"]["free"] == 200,
          "失败后改小页数重试成功（余量 1200 -> 200）")

    print("== 7. 百万页区间：正确性与内存/时间随区间数增长 ==")
    big_n = 2000
    span = 1_000_000
    # 段 sg：big_n 个互不重叠计费区间，每个跨度 span，全部计在 /g
    lines = ["cgroup,/g,{},0".format(big_n * span), "pid,1,/g", "pid,2,/g",
             "segment,sg"]
    for i in range(big_n):
        lines.append("charge,sg,{l},{r},/g".format(l=i * span, r=(i + 1) * span))
    lines.append("map,1,sg,0,{}".format(big_n * span))
    lines.append("map,2,sg,0,{}".format(big_n * span))
    t0 = time.perf_counter()
    big = drill.parse_snapshot("\n".join(lines) + "\n")
    vbig = drill.simulate(big, {1, 2}, {})
    t1 = time.perf_counter()
    check(vbig["groups"]["/g"]["shared_used"] == big_n * span,
          "20 亿页规模（{} 区间）计费正确".format(big_n))
    check(drill.length(drill.subtract(
        drill.union([(i * span, (i + 1) * span) for i in range(big_n)]),
        [(0, big_n * span)])) == 0, "百万端点区间差集正确")
    elapsed = t1 - t0
    check(elapsed < 5.0, "{} 区间解析+模拟耗时 {:.2f}s（随区间数线性，不物化逐页）"
          .format(big_n, elapsed))
    # 退出 1 后，因 2 仍全量映射，一页都不归还
    vbig1 = drill.simulate(big, {2}, {})
    check(vbig1["groups"]["/g"]["shared_used"] == big_n * span,
          "百万页规模下重叠映射：退出一个持有者不释放任何页")
    vbig0 = drill.simulate(big, set(), {})
    check(vbig0["groups"]["/g"]["shared_used"] == 0
          and vbig0["groups"]["/g"]["free"] == big_n * span,
          "最后持有者退出后全部归还")

    print("== 8. HTTP 路由：入口门禁、快照保存、退出/重启/重置/持久化 ==")
    tmp = tempfile.mkdtemp(prefix="drill-selftest-")
    db_path = os.path.join(tmp, "oom.db")
    try:
        app = create_app({"DATABASE": db_path, "SECRET_KEY": "t", "TESTING": True})
        c = app.test_client()
        make_confirmed_memcg_event(c)
        import sqlite3
        conn = sqlite3.connect(db_path)
        fp = conn.execute(
            "SELECT fingerprint FROM attributions WHERE event_no=7").fetchone()[0]
        conn.close()
        c.post("/confirm", data={"event_no": 7, "fingerprint": fp},
               follow_redirects=True)

        # 门禁：host 事件与未确认事件不可演练
        r = c.get("/events/8/drill", follow_redirects=True)
        check("仅已确认的触发组".encode() in r.data, "host 事件演练被拒")
        r = c.get("/events/7/drill")
        check(r.status_code == 200, "已确认 memcg 事件可进入演练页")
        r = c.get("/events")
        check("重启演练".encode() in r.data, "事件页出现演练入口")

        # 非法快照不保存
        r = c.post("/events/7/drill/snapshot",
                   data={"snapshot": "cgroup,/a,10,1\n"},
                   follow_redirects=True)
        check("快照未保存".encode() in r.data, "缺 PID 的快照被拒")

        # 保存样例快照
        r = c.post("/events/7/drill/snapshot", data={"snapshot": SAMPLE},
                   follow_redirects=True)
        check("快照已保存".encode() in r.data and b"6000" in r.data,
              "快照保存成功且页面渲染各组数据")
        check(b"-700" in r.data and b"800" in r.data, "页面显示初始余量")

        # 退出 2001：跨组回收 /b +400
        r = c.post("/events/7/drill/exit", data={"pid": 2001},
                   follow_redirects=True)
        check("组 /b 400 页".encode() in r.data, "页面提示跨组归还明细")
        check(b"1200" in r.data, "/b 余量变为 1200")

        # 重启失败：1500 > 1200，保持退出
        r = c.post("/events/7/drill/restart",
                   data={"pid": 2001, "private_pages": 1500},
                   follow_redirects=True)
        check("重启失败".encode() in r.data and "保持退出".encode() in r.data,
              "余量不足重启被拒且保持退出")
        r = c.get("/events/7/drill")
        check(b"1200" in r.data and b"restart_denied" in r.data,
              "失败后余量不变，日志记录 restart_denied")

        # 重试成功：1000 页
        r = c.post("/events/7/drill/restart",
                   data={"pid": 2001, "private_pages": 1000},
                   follow_redirects=True)
        check("重启成功".encode() in r.data, "改小页数后重启成功")
        r = c.get("/events/7/drill")
        check(b"200" in r.data and b"restart_ok" in r.data,
              "成功后 /b 余量 200，日志记录 restart_ok")

        # 再退出：归还 1000 私有页
        r = c.post("/events/7/drill/exit", data={"pid": 2001},
                   follow_redirects=True)
        check("归还重启私有页 1000 页".encode() in r.data,
              "再次退出提示归还私有页")
        check(b"1200" in r.data, "私有页归还后余量恢复 1200")

        # 重叠映射：退出 1001，s1 仅释放失去最后映射之外的部分（s3 700 页）
        r = c.post("/events/7/drill/exit", data={"pid": 1001},
                   follow_redirects=True)
        check(r.status_code == 200, "退出 1001 成功")
        r = c.get("/events/7/drill")
        check(b"1000" in r.data, "/a 余量由 -700 变为 1000（s3 700 页归还）")

        # 对存活 PID 点重启、对已退出 PID 点退出 -> 友好报错
        r = c.post("/events/7/drill/restart",
                   data={"pid": 1002, "private_pages": 1},
                   follow_redirects=True)
        check("仍存活".encode() in r.data, "存活 PID 重启被拒")
        r = c.post("/events/7/drill/exit", data={"pid": 1001},
                   follow_redirects=True)
        check("已处于退出状态".encode() in r.data, "重复退出被拒")

        # 重置
        r = c.post("/events/7/drill/reset", follow_redirects=True)
        check("演练已重置".encode() in r.data, "重置成功")
        r = c.get("/events/7/drill")
        check(b"-700" in r.data, "重置后恢复初始余量")

        # 持久化：新应用实例后状态仍在
        app2 = create_app({"DATABASE": db_path, "SECRET_KEY": "t",
                           "TESTING": True})
        r = app2.test_client().get("/events/7/drill")
        check(r.status_code == 200 and b"-700" in r.data,
              "重启应用后演练快照与初始状态保留")

        # 重新保存快照会重置演练状态
        c2 = app2.test_client()
        c2.post("/events/7/drill/exit", data={"pid": 1001},
                follow_redirects=True)
        c2.post("/events/7/drill/snapshot", data={"snapshot": SAMPLE},
                follow_redirects=True)
        r = c2.get("/events/7/drill")
        check(b"-700" in r.data, "重新保存快照后余量回到初始 -700")
        import sqlite3 as _sq
        conn = _sq.connect(db_path)
        logs = [row[0] for row in conn.execute(
            "SELECT action FROM drill_logs WHERE event_no=7 ORDER BY id")]
        alive = conn.execute(
            "SELECT COUNT(*) FROM drill_pids WHERE event_no=7 AND alive=1"
        ).fetchone()[0]
        conn.close()
        check(logs == ["snapshot"] and alive == 3,
              "重新保存快照后旧日志清空、仅留 snapshot，3 个 PID 全部存活")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n演练自测全部 {} 项检查通过".format(PASS))


if __name__ == "__main__":
    main()
