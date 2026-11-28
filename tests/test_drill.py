"""告警台自测：开警/恢复/数据不足/补录/更正/快进交错/阈值调整/校验与重置。

运行：python -m pytest tests/ -v
"""

import sqlite3
from types import SimpleNamespace

import pytest

from app import logic
from app.app import create_app


# ---------------------------------------------------------------- 工具


@pytest.fixture
def env(tmp_path):
    db_path = str(tmp_path / "drill.db")
    app = create_app(db_path=db_path)
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield SimpleNamespace(client=client, db=db_path)


def q(env, sql, args=()):
    conn = sqlite3.connect(env.db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def state(env):
    return q(env, "SELECT * FROM state WHERE id=1")[0]


def notifications(env):
    return q(env, "SELECT * FROM notifications ORDER BY id")


def judgments(env):
    return q(env, "SELECT * FROM judgments ORDER BY minute")


def jmap(env):
    return {j["minute"]: j for j in judgments(env)}


def changes(env):
    return q(env, "SELECT * FROM judgment_changes ORDER BY id")


def start(env, thr="0.5"):
    r = env.client.post("/start", data={"threshold": thr}, follow_redirects=True)
    assert r.status_code == 200
    return r


def put(env, m, req, fail):
    return env.client.post(
        "/metrics",
        data={"minute": m, "requests": req, "failures": fail},
        follow_redirects=True,
    )


def put_many(env, minutes, req, fail):
    for m in minutes:
        put(env, m, req, fail)


def adv(env, n):
    return env.client.post("/advance", data={"steps": n}, follow_redirects=True)


# ---------------------------------------------------------------- 纯逻辑


def test_window_stats_and_judge_units():
    metrics = {m: (10, 1) for m in range(30)}
    assert logic.window_stats(metrics, 29, 5)["requests"] == 50
    assert logic.window_stats(metrics, 29, 30)["rate"] == pytest.approx(0.1)
    # 窗口越过演练起点 -> 缺分钟
    assert logic.window_stats(metrics, 3, 5)["status"] == "missing"
    assert logic.window_stats(metrics, 4, 5)["status"] == "ok"
    # 两窗均超阈值 -> 开警
    j = logic.judge(metrics, 29, 0.05, "OK")
    assert j["decision"] == "ALERT" and j["alert_state"] == "ALERT"
    # 等于阈值不算“超”
    j = logic.judge(metrics, 29, 0.1, "OK")
    assert j["decision"] == "OK" and j["alert_state"] == "OK"
    # 数据不足保持原状态
    j = logic.judge({}, 0, 0.05, "ALERT")
    assert j["decision"] == "INSUFFICIENT" and j["alert_state"] == "ALERT"


# ---------------------------------------------------------------- 开警 / 恢复 / 数据不足


def test_open_alert_after_windows_fill(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 10, 6)  # 错误率 0.6
    adv(env, 30)
    js = judgments(env)
    assert len(js) == 30
    # 第 0~28 分钟 30 分钟窗口未齐 -> 数据不足
    assert all(j["decision"] == "INSUFFICIENT" for j in js[:29])
    assert js[29]["decision"] == "ALERT"
    assert js[29]["rate5"] == pytest.approx(0.6)
    assert js[29]["rate30"] == pytest.approx(0.6)
    ns = notifications(env)
    assert len(ns) == 1
    assert (ns[0]["minute"], ns[0]["old_state"], ns[0]["new_state"], ns[0]["cause"]) == (
        29, "OK", "ALERT", "settle")
    st = state(env)
    assert st["alert_state"] == "ALERT" and st["now_minute"] == 29


def test_recover_when_short_window_drops(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 10, 6)
    adv(env, 30)
    put_many(env, range(30, 40), 10, 0)
    adv(env, 10)
    # 第 30 分钟 5 分钟窗口错误率降至 24/50=0.48，未超 -> 恢复
    ns = notifications(env)
    assert [(n["minute"], n["new_state"]) for n in ns] == [(29, "ALERT"), (30, "OK")]
    assert state(env)["alert_state"] == "OK"


def test_missing_minutes_keep_state_and_no_notification(env):
    start(env, "0.5")
    adv(env, 30)  # 无任何数据
    js = judgments(env)
    assert len(js) == 30
    assert all(j["decision"] == "INSUFFICIENT" for j in js)
    assert js[29]["status5"] == "missing" and js[29]["status30"] == "missing"
    assert notifications(env) == []
    assert state(env)["alert_state"] == "OK"


def test_zero_request_window_is_insufficient(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 0, 0)
    adv(env, 30)
    j29 = jmap(env)[29]
    assert j29["decision"] == "INSUFFICIENT"
    assert j29["status5"] == "no_requests" and j29["status30"] == "no_requests"
    assert notifications(env) == []
    assert state(env)["alert_state"] == "OK"


# ---------------------------------------------------------------- 补录 / 更正


def test_backfill_missing_minutes_triggers_single_notification(env):
    start(env, "0.5")
    adv(env, 30)  # 先空跑 30 分钟，全部数据不足
    put_many(env, range(0, 30), 10, 6)  # 补录 0~29 分钟
    ns = notifications(env)
    # 只在补录使当前状态翻转时记一条通知，过往分钟不补发
    assert len(ns) == 1
    assert (ns[0]["minute"], ns[0]["old_state"], ns[0]["new_state"], ns[0]["cause"]) == (
        29, "OK", "ALERT", "correction")
    assert jmap(env)[29]["decision"] == "ALERT"
    assert state(env)["alert_state"] == "ALERT"
    cs = changes(env)
    assert any(c["minute"] == 29 and c["old_decision"] == "INSUFFICIENT"
               and c["new_decision"] == "ALERT" for c in cs)


def test_correction_changes_current_state_single_notification(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 10, 5)  # 错误率恰为 0.5，未超阈值
    adv(env, 30)
    assert notifications(env) == []
    put(env, 29, 10, 6)  # 更正第 29 分钟：5 分钟窗 26/50=0.52，30 分钟窗 151/300≈0.503
    ns = notifications(env)
    assert len(ns) == 1
    assert (ns[0]["minute"], ns[0]["new_state"], ns[0]["cause"]) == (29, "ALERT", "correction")
    j29 = jmap(env)[29]
    assert j29["decision"] == "ALERT"
    assert j29["rate5"] == pytest.approx(26 / 50)
    assert j29["rate30"] == pytest.approx(151 / 300)
    assert state(env)["alert_state"] == "ALERT"


def test_correction_of_history_no_current_change_no_notification(env):
    start(env, "0.05")
    put_many(env, range(0, 30), 100, 10)
    adv(env, 30)  # 第 29 分钟开警
    put_many(env, range(30, 35), 100, 0)
    adv(env, 5)  # 第 32 分钟恢复
    assert [(n["minute"], n["new_state"]) for n in notifications(env)] == [
        (29, "ALERT"), (32, "OK")]
    # 更正第 27 分钟：第 31 分钟的 5 分钟窗口变为 20/500=0.04，
    # 判断由告警翻为正常，但当前状态不变
    put(env, 27, 100, 0)
    ns = notifications(env)
    assert len(ns) == 2  # 已发通知保留，不补发、不新增
    js = jmap(env)
    assert js[31]["decision"] == "OK"
    assert js[29]["decision"] == "ALERT"  # 第 29 分钟判断不受影响
    cs = changes(env)
    assert any(c["minute"] == 31 and c["old_decision"] == "ALERT"
               and c["new_decision"] == "OK" for c in cs)
    assert state(env)["alert_state"] == "OK"


# ---------------------------------------------------------------- 快进与交错


def test_fast_forward_settles_each_minute(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 10, 6)
    put_many(env, range(30, 40), 10, 0)
    adv(env, 40)  # 一次快进 40 分钟，逐分钟结算
    ns = notifications(env)
    assert [(n["minute"], n["old_state"], n["new_state"], n["cause"]) for n in ns] == [
        (29, "OK", "ALERT", "settle"),
        (30, "ALERT", "OK", "settle"),
    ]
    assert len(judgments(env)) == 40
    st = state(env)
    assert st["now_minute"] == 39 and st["alert_state"] == "OK"


def test_interleaved_correction_and_advance(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 10, 6)
    adv(env, 30)  # 第 29 分钟开警
    put_many(env, range(30, 35), 10, 0)
    adv(env, 5)  # 第 30 分钟恢复
    # 更正第 29 分钟 -> 历史判断改写，但已发通知保留、当前状态不变
    put(env, 29, 10, 0)
    js = jmap(env)
    assert js[29]["decision"] == "OK"
    assert len(notifications(env)) == 2
    assert state(env)["alert_state"] == "OK"
    # 快进 5 分钟，无数据 -> 数据不足，状态保持
    adv(env, 5)
    assert len(notifications(env)) == 2
    assert all(jmap(env)[m]["decision"] == "INSUFFICIENT" for m in range(35, 40))
    # 交错补录 35~39 分钟 -> 第 37 分钟起判断翻为告警，当前状态变化记一条通知
    put_many(env, range(35, 40), 10, 10)
    ns = notifications(env)
    assert [(n["minute"], n["new_state"], n["cause"]) for n in ns] == [
        (29, "ALERT", "settle"),
        (30, "OK", "settle"),
        (39, "ALERT", "correction"),
    ]
    js = jmap(env)
    assert js[35]["decision"] == "OK"
    assert js[37]["decision"] == "ALERT"
    assert js[39]["decision"] == "ALERT"
    assert state(env)["alert_state"] == "ALERT"


# ---------------------------------------------------------------- 阈值调整 / 校验 / 重置


def test_threshold_update_recomputes_all(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 10, 3)  # 错误率 0.3
    adv(env, 30)
    assert notifications(env) == []
    r = env.client.post("/threshold", data={"threshold": "0.2"}, follow_redirects=True)
    assert r.status_code == 200
    ns = notifications(env)
    assert len(ns) == 1
    assert (ns[0]["minute"], ns[0]["new_state"], ns[0]["cause"]) == (29, "ALERT", "threshold")
    js = jmap(env)
    assert js[29]["decision"] == "ALERT"
    assert js[0]["decision"] == "INSUFFICIENT"  # 早期分钟仍数据不足


def test_validation_and_atomicity(env):
    # 未开始演练：录入与快进均被拒绝，且不落任何数据
    r = put(env, 0, 10, 1)
    assert "演练尚未开始" in r.get_data(as_text=True)
    r = adv(env, 5)
    assert "演练尚未开始" in r.get_data(as_text=True)
    assert q(env, "SELECT * FROM metrics") == []
    assert q(env, "SELECT * FROM judgments") == []

    start(env, "0.5")
    # 失败数 > 请求数：拒绝且不写库
    r = put(env, 0, 10, 11)
    assert "失败数不能大于请求数" in r.get_data(as_text=True)
    assert q(env, "SELECT * FROM metrics") == []
    # 阈值越界
    r = env.client.post("/threshold", data={"threshold": "1.5"}, follow_redirects=True)
    assert "阈值需在 0~1 之间" in r.get_data(as_text=True)
    # 重复开始
    r = start(env, "0.5")
    assert "演练已开始" in r.get_data(as_text=True)
    # 快进步数越界
    r = env.client.post("/advance", data={"steps": 0}, follow_redirects=True)
    assert "前进分钟数" in r.get_data(as_text=True)
    assert state(env)["now_minute"] == -1


def test_reset_clears_everything(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 10, 6)
    adv(env, 30)
    assert notifications(env)
    env.client.post("/reset", follow_redirects=True)
    st = state(env)
    assert st["started"] == 0 and st["now_minute"] == -1 and st["alert_state"] == "OK"
    for table in ("metrics", "judgments", "notifications", "judgment_changes"):
        assert q(env, f"SELECT * FROM {table}") == []
