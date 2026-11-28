"""Flask 应用：告警台页面与操作入口。"""

import os

from flask import Flask, flash, g, redirect, render_template, request, url_for

from . import db as dbmod
from . import logic
from .logic import DrillError

DECISION_LABELS = {"OK": "正常", "ALERT": "告警", "INSUFFICIENT": "数据不足"}
STATE_LABELS = {"OK": "正常", "ALERT": "告警中"}
CAUSE_LABELS = {
    "settle": "时钟结算",
    "correction": "补录/更正",
    "threshold": "阈值调整",
    "silence_end": "静默到期",
    "silence_release": "解除静默",
}
SILENCE_LABELS = {
    "pending": "待生效",
    "active": "生效中",
    "released": "已提前解除",
    "ended": "已到期",
}

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "drill.db")


def create_app(db_path=None):
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or os.environ.get("DRILL_DB") or DEFAULT_DB
    app.secret_key = os.environ.get("SECRET_KEY", "drill-console-dev-key")
    dbmod.init_db(app.config["DB_PATH"])

    def get_conn():
        if "db" not in g:
            g.db = dbmod.connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_conn(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ------------------------------------------------------------ 模板助手

    def pct(value):
        return "—" if value is None else f"{value * 100:.2f}%"

    app.jinja_env.globals.update(
        pct=pct,
        decision_label=lambda d: DECISION_LABELS.get(d, d),
        state_label=lambda s: STATE_LABELS.get(s, s),
        cause_label=lambda c: CAUSE_LABELS.get(c, c),
        silence_label=lambda s: SILENCE_LABELS.get(s, s),
    )

    # ------------------------------------------------------------ 输入校验

    def parse_threshold(raw):
        s = (raw or "").strip()
        try:
            if s.endswith("%"):
                value = float(s[:-1].strip()) / 100.0
            else:
                value = float(s)
        except ValueError:
            raise DrillError("阈值格式不正确：请输入 0~1 的小数（如 0.05）或百分数（如 5%）。")
        if not 0.0 <= value <= 1.0:
            raise DrillError("阈值需在 0~1 之间。")
        return value

    def parse_int(raw, name, lo, hi):
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            raise DrillError(f"{name}必须是整数。")
        if not lo <= value <= hi:
            raise DrillError(f"{name}需在 {lo}~{hi} 之间。")
        return value

    # ------------------------------------------------------------ 页面

    @app.get("/")
    def index():
        conn = get_conn()
        st = logic.get_state(conn)
        ctx = dict(st=st, judgments=[], notifications=[], changes=[], metrics=[], latest=None,
                   silence=logic.silence_status(st), last_notified=None)
        if st["started"]:
            ctx["judgments"] = conn.execute(
                "SELECT * FROM judgments ORDER BY minute DESC LIMIT 300"
            ).fetchall()
            ctx["notifications"] = conn.execute(
                "SELECT * FROM notifications ORDER BY id DESC LIMIT 200"
            ).fetchall()
            ctx["changes"] = conn.execute(
                "SELECT * FROM judgment_changes ORDER BY id DESC LIMIT 200"
            ).fetchall()
            ctx["metrics"] = conn.execute(
                "SELECT * FROM metrics ORDER BY minute DESC LIMIT 15"
            ).fetchall()
            ctx["latest"] = ctx["judgments"][0] if ctx["judgments"] else None
            ctx["last_notified"] = logic.last_notified_state(conn)
        return render_template("index.html", **ctx)

    # ------------------------------------------------------------ 操作
    # 每个操作都在一个事务内完成：数据、当前告警状态、新增通知一同生效。

    @app.post("/start")
    def start():
        conn = get_conn()
        try:
            threshold = parse_threshold(request.form.get("threshold"))
            with dbmod.transaction(conn):
                logic.start_drill(conn, threshold)
            flash(f"演练已开始，错误率阈值 {pct(threshold)}。", "ok")
        except DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/reset")
    def reset():
        conn = get_conn()
        with dbmod.transaction(conn):
            logic.reset_drill(conn)
        flash("演练数据已清空，可重新开始。", "ok")
        return redirect(url_for("index"))

    @app.post("/metrics")
    def metrics():
        conn = get_conn()
        try:
            minute = parse_int(request.form.get("minute"), "分钟", 0, logic.MAX_MINUTE)
            requests_ = parse_int(request.form.get("requests"), "请求数", 0, 10**12)
            failures = parse_int(request.form.get("failures"), "失败数", 0, 10**12)
            if failures > requests_:
                raise DrillError("失败数不能大于请求数。")
            with dbmod.transaction(conn):
                logic.upsert_metric(conn, minute, requests_, failures)
            flash(f"第 {minute} 分钟数据已保存（请求 {requests_}，失败 {failures}），受影响判断已刷新。", "ok")
        except DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/advance")
    def advance():
        conn = get_conn()
        try:
            steps = parse_int(request.form.get("steps"), "前进分钟数", 1, logic.MAX_ADVANCE_STEPS)
            with dbmod.transaction(conn):
                now = logic.advance(conn, steps)
            flash(f"时钟已快进 {steps} 分钟，当前第 {now} 分钟。", "ok")
        except DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/threshold")
    def threshold():
        conn = get_conn()
        try:
            value = parse_threshold(request.form.get("threshold"))
            with dbmod.transaction(conn):
                logic.update_threshold(conn, value)
            flash(f"阈值已更新为 {pct(value)}，全部已结算判断已重算。", "ok")
        except DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/silence")
    def silence():
        conn = get_conn()
        try:
            start = parse_int(request.form.get("start"), "静默起点", 0, logic.MAX_MINUTE)
            end = parse_int(request.form.get("end"), "静默终点", 0, logic.MAX_MINUTE)
            if end <= start:
                raise DrillError("静默终点必须大于起点。")
            with dbmod.transaction(conn):
                logic.set_silence(conn, start, end)
            flash(f"静默已预设：第 {start} 分钟起至第 {end} 分钟前（含起点、不含终点）。", "ok")
        except DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/silence/release")
    def silence_release():
        conn = get_conn()
        try:
            with dbmod.transaction(conn):
                status, current, old = logic.release_silence(conn)
            if status == "released":
                flash(
                    f"静默已解除，按当前状态补记一条"
                    f"{'开警' if current == 'ALERT' else '恢复'}"
                    f"（{STATE_LABELS.get(old, old)}→{STATE_LABELS.get(current, current)}），"
                    "接警已恢复。",
                    "ok",
                )
            elif status == "unchanged":
                flash("静默已解除；当前状态与最后一条通知一致，未新增接警记录。", "ok")
            else:
                flash("当前没有生效中的静默（可能已被解除或已到期），未产生通知。", "ok")
        except DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
