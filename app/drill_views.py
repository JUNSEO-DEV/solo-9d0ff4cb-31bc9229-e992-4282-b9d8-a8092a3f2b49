"""cgroup OOM 重启演练路由。

仅已确认（active）且触发范围为 memcg 的事件可演练；演练状态按事件落库，
重启容器后仍可继续。所有计算委托给不依赖 Flask 的 ``app.drill``。
"""
from flask import (Blueprint, flash, redirect, render_template, request,
                   url_for)

from . import core, drill
from .db import get_db

bp = Blueprint("drill", __name__)

SAMPLE_FILENAME = "sample_data/drill_snapshot.txt"


def _load_sample_text():
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        SAMPLE_FILENAME)
    with open(path, encoding="utf-8") as f:
        return f.read()


def _require_eligible(db, event_no):
    ev = db.execute("SELECT * FROM events WHERE event_no = ?",
                    (event_no,)).fetchone()
    if ev is None:
        flash("事件 {} 不存在".format(event_no), "error")
        return None, None
    conf = db.execute(
        "SELECT * FROM confirmations WHERE event_no = ? AND state = 'active'",
        (event_no,)).fetchone()
    if conf is None or ev["scope"] != "memcg":
        flash("仅已确认的触发组（memcg）OOM 事件可做重启演练", "error")
        return None, None
    return ev, conf


def _get_snapshot(db, event_no):
    row = db.execute(
        "SELECT snapshot FROM drill_snapshots WHERE event_no = ?",
        (event_no,)).fetchone()
    if row is None:
        return None, None
    return drill.parse_snapshot(row["snapshot"]), row["snapshot"]


def _load_state(db, event_no, snap):
    rows = db.execute(
        "SELECT * FROM drill_pids WHERE event_no = ?", (event_no,)).fetchall()
    if not rows:  # 首次进入：全部存活，无私有页
        return set(snap.pids), {}
    alive, private = set(), {}
    for r in rows:
        if r["alive"]:
            alive.add(r["pid"])
        if r["restart_private"]:
            private[r["pid"]] = r["restart_private"]
    return alive, private


def _log(db, event_no, action, detail):
    db.execute(
        "INSERT INTO drill_logs (event_no, action, detail, created_at) "
        "VALUES (?, ?, ?, ?)",
        (event_no, action, detail, core.now_iso()))


def _build_page(db, event_no, ev, conf, form_text=None, load_sample=False):
    snap_row = db.execute(
        "SELECT snapshot, updated_at FROM drill_snapshots WHERE event_no = ?",
        (event_no,)).fetchone()
    if load_sample:
        text = _load_sample_text()
    elif form_text is not None:
        text = form_text
    elif snap_row is not None:
        text = snap_row["snapshot"]
    else:
        text = ""

    view = holders = logs = snap = None
    if snap_row is not None and not load_sample and form_text is None:
        try:
            snap = drill.parse_snapshot(snap_row["snapshot"])
            alive, private = _load_state(db, event_no, snap)
            view = drill.simulate(snap, alive, private)
            holders = {
                seg_id: {
                    (l, r): drill.holders_in_view(view, seg_id, (l, r))
                    for l, r, _group in snap.charges[seg_id]
                }
                for seg_id in snap.segments
            }
            logs = db.execute(
                "SELECT * FROM drill_logs WHERE event_no = ? ORDER BY id",
                (event_no,)).fetchall()
        except drill.DrillError as e:
            flash("已保存的快照无法解析：{}".format(e), "error")
    return render_template(
        "drill.html", event_no=event_no, ev=ev, conf=conf,
        snapshot_text=text, has_snapshot=snap_row is not None,
        snap_updated=snap_row["updated_at"] if snap_row else None,
        view=view, holders=holders, logs=logs, snap=snap)


@bp.route("/events/<int:event_no>/drill")
def drill_page(event_no):
    db = get_db()
    ev, conf = _require_eligible(db, event_no)
    if ev is None:
        return redirect(url_for("main.events"))
    load_sample = request.args.get("sample") == "1"
    return _build_page(db, event_no, ev, conf, load_sample=load_sample)


@bp.route("/events/<int:event_no>/drill/snapshot", methods=["POST"])
def save_snapshot(event_no):
    db = get_db()
    ev, _ = _require_eligible(db, event_no)
    if ev is None:
        return redirect(url_for("main.events"))
    text = request.form.get("snapshot", "")
    try:
        snap = drill.parse_snapshot(text)
    except drill.DrillError as e:
        flash("快照未保存：{}".format(e), "error")
        conf = db.execute(
            "SELECT * FROM confirmations WHERE event_no=? AND state='active'",
            (event_no,)).fetchone()
        return _build_page(db, event_no, ev, conf, form_text=text)
    db.execute(
        """INSERT INTO drill_snapshots (event_no, snapshot, updated_at)
           VALUES (?, ?, ?)
           ON CONFLICT(event_no) DO UPDATE SET
               snapshot = excluded.snapshot, updated_at = excluded.updated_at""",
        (event_no, text, core.now_iso()))
    # 重新载入快照：PID 状态重置为初始（全部存活、无私有页）
    db.execute("DELETE FROM drill_pids WHERE event_no = ?", (event_no,))
    db.execute("DELETE FROM drill_logs WHERE event_no = ?", (event_no,))
    for pid, group in snap.pids.items():
        db.execute(
            "INSERT INTO drill_pids (event_no, pid, alive, restart_group, "
            "restart_private) VALUES (?, ?, 1, ?, 0)",
            (event_no, pid, group))
    _log(db, event_no, "snapshot",
         "载入快照：{} 个组、{} 个 PID、{} 个共享段".format(
             len(snap.cgroups), len(snap.pids), len(snap.segments)))
    db.commit()
    flash("快照已保存，演练状态已重置为初始快照", "ok")
    return redirect(url_for(".drill_page", event_no=event_no))


@bp.route("/events/<int:event_no>/drill/exit", methods=["POST"])
def exit_pid(event_no):
    db = get_db()
    ev, _ = _require_eligible(db, event_no)
    if ev is None:
        return redirect(url_for("main.events"))
    try:
        pid = int(request.form.get("pid", ""))
    except ValueError:
        flash("PID 不合法", "error")
        return redirect(url_for(".drill_page", event_no=event_no))
    snap, _ = _get_snapshot(db, event_no)
    if snap is None:
        flash("请先保存快照", "error")
        return redirect(url_for(".drill_page", event_no=event_no))
    row = db.execute(
        "SELECT * FROM drill_pids WHERE event_no = ? AND pid = ?",
        (event_no, pid)).fetchone()
    if row is None:
        flash("快照中没有 PID {}".format(pid), "error")
        return redirect(url_for(".drill_page", event_no=event_no))
    if not row["alive"]:
        flash("PID {} 已处于退出状态".format(pid), "error")
        return redirect(url_for(".drill_page", event_no=event_no))

    before_alive, before_private = _load_state(db, event_no, snap)
    before = drill.simulate(snap, before_alive, before_private)
    after_alive = before_alive - {pid}
    after = drill.simulate(snap, after_alive,
                           {p: n for p, n in before_private.items() if p in after_alive})

    released = {g: before["groups"][g]["shared_used"]
                - after["groups"][g]["shared_used"]
                for g in snap.cgroups}
    released = {g: n for g, n in released.items() if n}
    private_back = before_private.get(pid, 0)
    db.execute(
        "UPDATE drill_pids SET alive = 0 WHERE event_no = ? AND pid = ?",
        (event_no, pid))
    if private_back:
        # 再次退出：重启时计的私有页随之归还（行保留，页数清零）
        db.execute(
            "UPDATE drill_pids SET restart_private = 0 "
            "WHERE event_no = ? AND pid = ?", (event_no, pid))
    detail = "PID {}（组 {}）退出".format(pid, row["restart_group"])
    if released:
        detail += "；共享页归还：" + "，".join(
            "组 {} {} 页".format(g, n) for g, n in sorted(released.items()))
    else:
        detail += "；无共享页成为最后映射而归还"
    if private_back:
        detail += "；归还重启私有页 {} 页".format(private_back)
    _log(db, event_no, "exit", detail)
    db.commit()
    flash(detail, "ok")
    return redirect(url_for(".drill_page", event_no=event_no))


@bp.route("/events/<int:event_no>/drill/restart", methods=["POST"])
def restart_pid(event_no):
    db = get_db()
    ev, _ = _require_eligible(db, event_no)
    if ev is None:
        return redirect(url_for("main.events"))
    try:
        pid = int(request.form.get("pid", ""))
        pages = int(request.form.get("private_pages", ""))
    except ValueError:
        flash("PID 与私有页数必须为整数", "error")
        return redirect(url_for(".drill_page", event_no=event_no))
    if pages < 0:
        flash("私有页数不能为负", "error")
        return redirect(url_for(".drill_page", event_no=event_no))
    snap, _ = _get_snapshot(db, event_no)
    if snap is None:
        flash("请先保存快照", "error")
        return redirect(url_for(".drill_page", event_no=event_no))
    row = db.execute(
        "SELECT * FROM drill_pids WHERE event_no = ? AND pid = ?",
        (event_no, pid)).fetchone()
    if row is None:
        flash("快照中没有 PID {}".format(pid), "error")
        return redirect(url_for(".drill_page", event_no=event_no))
    if row["alive"]:
        flash("PID {} 仍存活，无需重启".format(pid), "error")
        return redirect(url_for(".drill_page", event_no=event_no))

    group = row["restart_group"]  # 退出前所在组
    alive, private = _load_state(db, event_no, snap)
    view = drill.simulate(snap, alive, private)
    free = view["groups"][group]["free"]
    if pages > free:
        _log(db, event_no, "restart_denied",
             "PID {} 在组 {} 重启被拒：需私有页 {}，余量仅 {}，保持退出".format(
                 pid, group, pages, free))
        db.commit()
        flash("重启失败：组 {} 余量 {} 页不足（需 {} 页），PID {} 保持退出状态"
              .format(group, free, pages, pid), "error")
        return redirect(url_for(".drill_page", event_no=event_no))

    db.execute(
        "UPDATE drill_pids SET alive = 1, restart_private = ? "
        "WHERE event_no = ? AND pid = ?", (pages, event_no, pid))
    _log(db, event_no, "restart_ok",
         "PID {} 在退出前所在组 {} 重启成功：新计私有页 {}（余量 {} → {}）".format(
             pid, group, pages, free, free - pages))
    db.commit()
    flash("重启成功：PID {} 在组 {} 新计私有页 {} 页（不重建共享映射）"
          .format(pid, group, pages), "ok")
    return redirect(url_for(".drill_page", event_no=event_no))


@bp.route("/events/<int:event_no>/drill/reset", methods=["POST"])
def reset(event_no):
    db = get_db()
    ev, _ = _require_eligible(db, event_no)
    if ev is None:
        return redirect(url_for("main.events"))
    snap, _ = _get_snapshot(db, event_no)
    if snap is None:
        flash("请先保存快照", "error")
        return redirect(url_for(".drill_page", event_no=event_no))
    db.execute("DELETE FROM drill_pids WHERE event_no = ?", (event_no,))
    db.execute("DELETE FROM drill_logs WHERE event_no = ?", (event_no,))
    for pid, group in snap.pids.items():
        db.execute(
            "INSERT INTO drill_pids (event_no, pid, alive, restart_group, "
            "restart_private) VALUES (?, ?, 1, ?, 0)",
            (event_no, pid, group))
    _log(db, event_no, "reset", "演练重置为初始快照（全部 PID 存活）")
    db.commit()
    flash("演练已重置", "ok")
    return redirect(url_for(".drill_page", event_no=event_no))
