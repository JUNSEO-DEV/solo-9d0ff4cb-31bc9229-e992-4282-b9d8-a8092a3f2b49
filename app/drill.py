"""cgroup OOM 重启演练：区间运算、快照解析与退出/重启模拟（不依赖 Flask，便于自测）。

区间一律为左闭右开 ``[start, end)``，端点为非负整数（页数），用 ``(start, end)``
元组表示。同一段的已计费区间互不重叠；PID 的映射区间可以重叠。

关键语义：
- 进程退出时，某段中**失去最后一处存活映射**的已计费页才归还给该页的计费组；
  仍被其他存活 PID 映射的页不归还（计费组继续占用）。
- 重启只在退出前所在组尝试，仅新增私有页计费；重启出的进程不重新建立共享映射，
  因此再次退出只归还这些私有页。
- 区间按“区间数”存储与运算，不物化逐页数组，端点可以超过百万页。
"""

# 快照文本行类型
KIND_CGROUP = "cgroup"
KIND_PID = "pid"
KIND_SEGMENT = "segment"
KIND_CHARGE = "charge"
KIND_MAP = "map"
LINE_KINDS = (KIND_CGROUP, KIND_PID, KIND_SEGMENT, KIND_CHARGE, KIND_MAP)


class DrillError(ValueError):
    """快照数据或演练操作不合法。"""


# ---------------------------------------------------------------- 区间运算

def union(intervals):
    """合并为互不重叠的有序区间；输入允许乱序与重叠。"""
    ordered = sorted(intervals)
    if not ordered:
        return []
    out = []
    cur_l, cur_r = ordered[0]
    for l, r in ordered[1:]:
        if l <= cur_r:  # 相邻（l == cur_r）也可合并，结果等价
            if r > cur_r:
                cur_r = r
        else:
            out.append((cur_l, cur_r))
            cur_l, cur_r = l, r
    out.append((cur_l, cur_r))
    return out


def intersect(a, b):
    """两个有序不重叠区间列表的交集。"""
    out = []
    i = j = 0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if lo < hi:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def subtract(a, b):
    """有序不重叠区间列表之差 ``a - b``（b 也需有序不重叠）。两指针线性扫描。"""
    out = []
    j = 0
    for l, r in a:
        cur = l
        while j < len(b) and b[j][1] <= l:
            j += 1
        k = j
        while k < len(b) and b[k][0] < r:
            bl, br = b[k]
            if bl > cur:
                out.append((cur, min(bl, r)))
            if br >= r:
                cur = r
                break
            cur = br
            k += 1
        if cur < r:
            out.append((cur, r))
    return out


def length(intervals):
    """区间总页数（端点可为任意大整数）。"""
    return sum(r - l for l, r in intervals)


# ---------------------------------------------------------------- 数据结构

class Snapshot:
    """一份内存快照（不可变语义，模拟所需的全部输入）。"""

    def __init__(self, cgroups, pids, segments, charges, maps):
        self.cgroups = cgroups          # {name: limit_pages(int)}
        self.other_usage = {}           # {name: other_pages(int)}
        self.pids = pids                # {pid: cgroup_name}
        self.segments = segments        # [seg_id, ...]（按首次出现排序）
        self.charges = charges          # {seg_id: [(start, end, charge_group), ...]}
        self.maps = maps                # {pid: {seg_id: [(start, end), ...]}}


def _parse_int(tokens, idx, lineno, what):
    try:
        return int(tokens[idx])
    except (IndexError, ValueError):
        raise DrillError("第 {} 行：{} 必须是整数".format(lineno, what))


def _parse_interval(tokens, lineno, what="区间端点"):
    try:
        start, end = int(tokens[0]), int(tokens[1])
    except (IndexError, ValueError):
        raise DrillError("第 {} 行：{} 必须是两个整数 start,end".format(lineno, what))
    if start < 0 or end <= start:
        raise DrillError(
            "第 {} 行：区间需满足 0 <= start < end（左闭右开）".format(lineno))
    return start, end


def parse_snapshot(text):
    """解析快照文本。

    行格式（``#`` 开头为注释，空行忽略）::

        cgroup, <组名>, <页数上限>, <其他占用页>
        pid,    <PID>, <当前所在组>
        segment,<段ID>
        charge, <段ID>, <start>, <end>, <计费组>      # 同段计费区间互不重叠
        map,    <PID>, <段ID>, <start>, <end>         # 映射区间可重叠
    """
    cgroups, other_usage, pids = {}, {}, {}
    seg_order, charges, maps = [], {}, {}
    has_cgroup_line = set()

    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        tokens = [t.strip() for t in line.split(",")]
        kind = tokens[0]
        if kind not in LINE_KINDS:
            raise DrillError(
                "第 {} 行：未知类型 {!r}（应为 cgroup/pid/segment/charge/map 之一）"
                .format(lineno, kind))

        if kind == KIND_CGROUP:
            if len(tokens) < 4:
                raise DrillError(
                    "第 {} 行：cgroup 行格式为 cgroup,组名,页数上限,其他占用"
                    .format(lineno))
            name = tokens[1]
            if not name:
                raise DrillError("第 {} 行：组名不能为空".format(lineno))
            limit = _parse_int(tokens, 2, lineno, "页数上限")
            other = _parse_int(tokens, 3, lineno, "其他占用页")
            if limit < 0 or other < 0:
                raise DrillError("第 {} 行：页数上限与其他占用不能为负".format(lineno))
            if name in has_cgroup_line:
                raise DrillError("第 {} 行：组 {} 重复定义".format(lineno, name))
            has_cgroup_line.add(name)
            cgroups[name] = limit
            other_usage[name] = other

        elif kind == KIND_PID:
            if len(tokens) < 3:
                raise DrillError(
                    "第 {} 行：pid 行格式为 pid,PID,当前所在组".format(lineno))
            try:
                pid = int(tokens[1])
            except ValueError:
                raise DrillError("第 {} 行：PID 必须是整数".format(lineno))
            if pid <= 0:
                raise DrillError("第 {} 行：PID 必须为正整数".format(lineno))
            group = tokens[2]
            if pid in pids:
                raise DrillError("第 {} 行：PID {} 重复定义".format(lineno, pid))
            pids[pid] = group
            maps[pid] = {}

        elif kind == KIND_SEGMENT:
            if len(tokens) < 2 or not tokens[1]:
                raise DrillError("第 {} 行：segment 行需带段 ID".format(lineno))
            seg_id = tokens[1]
            if seg_id in charges:
                raise DrillError(
                    "第 {} 行：段 {} 重复定义".format(lineno, seg_id))
            seg_order.append(seg_id)
            charges[seg_id] = []

        elif kind == KIND_CHARGE:
            if len(tokens) < 5:
                raise DrillError(
                    "第 {} 行：charge 行格式为 charge,段ID,start,end,计费组"
                    .format(lineno))
            seg_id = tokens[1]
            start, end = _parse_interval(tokens[2:4], lineno, "计费区间")
            group = tokens[4]
            if group not in cgroups:
                raise DrillError(
                    "第 {} 行：计费组 {} 未定义".format(lineno, group))
            if seg_id not in charges:
                raise DrillError(
                    "第 {} 行：计费段 {} 未用 segment 行声明".format(lineno, seg_id))
            charges[seg_id].append((start, end, group))

        else:  # map
            if len(tokens) < 5:
                raise DrillError(
                    "第 {} 行：map 行格式为 map,PID,段ID,start,end".format(lineno))
            try:
                pid = int(tokens[1])
            except ValueError:
                raise DrillError("第 {} 行：PID 必须是整数".format(lineno))
            seg_id = tokens[2]
            start, end = _parse_interval(tokens[3:5], lineno, "映射区间")
            if pid not in pids:
                raise DrillError(
                    "第 {} 行：映射所属 PID {} 未定义".format(lineno, pid))
            if seg_id not in charges:
                raise DrillError(
                    "第 {} 行：映射段 {} 未用 segment 行声明".format(lineno, seg_id))
            maps[pid].setdefault(seg_id, []).append((start, end))

    if not cgroups:
        raise DrillError("快照至少需要一个 cgroup")
    if not pids:
        raise DrillError("快照至少需要一个 PID")
    unknown_pid_groups = sorted({g for g in pids.values() if g not in cgroups})
    if unknown_pid_groups:
        raise DrillError("PID 所在组未定义: " + ", ".join(unknown_pid_groups))

    snap = Snapshot(cgroups, pids, seg_order, charges, maps)
    snap.other_usage = other_usage
    validate_charges(snap)
    return snap


def validate_charges(snap):
    """交叉校验：同段计费区间互不重叠；映射必须落在该段已计费页范围内。"""
    for seg_id in snap.segments:
        rows = snap.charges[seg_id]
        ivs = sorted((l, r) for l, r, _ in rows)
        for (l1, r1), (l2, r2) in zip(ivs, ivs[1:]):
            if l2 < r1:
                raise DrillError(
                    "段 {} 的计费区间 [{},{}) 与 [{},{}) 重叠".format(
                        seg_id, l1, r1, l2, r2))
        charged = union(ivs)
        for pid, per_seg in snap.maps.items():
            if seg_id not in per_seg:
                continue
            mapped = union(per_seg[seg_id])
            outside = subtract(mapped, charged)
            if outside:
                l, r = outside[0]
                raise DrillError(
                    "PID {} 对段 {} 的映射 [{},{}) 落在已计费页范围之外"
                    .format(pid, seg_id, l, r))


# ---------------------------------------------------------------- 模拟

def simulate(snap, alive_pids, restart_private):
    """纯函数模拟。

    参数：
      alive_pids:       当前仍存活的 PID 集合（未退出，或退出后重启成功）。
      restart_private:  {pid: 私有页数}，重启成功后在退出前所在组新计的私有页。

    返回 dict：
      groups: {组: {limit, other, shared_used, private_used, used, free,
                    held: {seg_id: 区间列表}}}
      pids:   {pid: {cgroup, alive, private_pages, mapped: {seg_id: 区间}}}
      alive, exited: PID 列表
    """
    alive = set(alive_pids)
    unknown = alive - set(snap.pids)
    if unknown:
        raise DrillError("未知 PID: " + ", ".join(map(str, sorted(unknown))))
    stale = set(restart_private) - alive
    if stale:
        raise DrillError(
            "重启私有页只能记在存活 PID 上，以下 PID 未存活: "
            + ", ".join(map(str, sorted(stale))))

    # 每个存活 PID：原始映射（合并重叠后）；重启出的进程不重建共享映射
    live_maps = {}
    for pid in alive:
        if pid in restart_private:
            live_maps[pid] = {}
        else:
            live_maps[pid] = {s: union(ivs)
                              for s, ivs in snap.maps[pid].items()}

    # 每个段：所有存活映射的并集 —— 仍被至少一处映射持有的页
    held_union = {}
    for seg_id in snap.segments:
        held_union[seg_id] = union(
            iv for pid in alive for iv in live_maps[pid].get(seg_id, []))

    groups = {}
    for name, limit in snap.cgroups.items():
        groups[name] = {
            "limit": limit, "other": snap.other_usage[name],
            "shared_used": 0, "private_used": 0, "held": {},
        }

    # 已计费页：仍在 held_union 内的继续计费（按原计费组），否则视为已归还
    for seg_id in snap.segments:
        held = held_union[seg_id]
        for l, r, group in snap.charges[seg_id]:
            kept = intersect([(l, r)], held)
            if kept:
                g = groups[group]
                g["shared_used"] += length(kept)
                g["held"].setdefault(seg_id, [])
                g["held"][seg_id] = union(g["held"][seg_id] + kept)

    # 重启成功的私有页，计在退出前所在组
    pid_views = {}
    for pid, group in snap.pids.items():
        is_alive = pid in alive
        private_pages = restart_private.get(pid, 0) if is_alive else 0
        if is_alive and private_pages:
            groups[group]["private_used"] += private_pages
        pid_views[pid] = {
            "cgroup": group, "alive": is_alive,
            "private_pages": private_pages,
            "mapped": live_maps.get(pid, {}) if is_alive else {},
        }

    for name, g in groups.items():
        g["used"] = g["other"] + g["shared_used"] + g["private_used"]
        g["free"] = g["limit"] - g["used"]

    return {
        "groups": groups,
        "pids": pid_views,
        "alive": sorted(alive),
        "exited": sorted(set(snap.pids) - alive),
    }


def holders_in_view(view, seg_id, interval):
    """基于 simulate 结果计算某段区间的持有者（仍映射该区间的存活 PID）。

    重启出的进程不带共享映射，其 ``mapped`` 自然为空，不会出现在结果里。
    """
    target = union([interval])
    out = []
    for pid in view["alive"]:
        ivs = view["pids"][pid]["mapped"].get(seg_id, [])
        if intersect(ivs, target):
            out.append(pid)
    return out
