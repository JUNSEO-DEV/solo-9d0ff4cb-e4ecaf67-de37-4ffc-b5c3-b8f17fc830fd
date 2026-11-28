"""告警台自测：开警/恢复/数据不足/补录/更正/快进交错/阈值调整/校验与重置/静默。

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


def silence(env, start, end):
    return env.client.post(
        "/silence", data={"start": start, "end": end}, follow_redirects=True
    )


def release(env):
    return env.client.post("/silence/release", follow_redirects=True)


def notif_rows(env):
    return [
        (n["minute"], n["old_state"], n["new_state"], n["cause"])
        for n in notifications(env)
    ]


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


# ---------------------------------------------------------------- 静默
# 基线：0~29 分钟 10/6（0.6）使第 29 分钟开警（通知 A）；30 分钟起 10/0 恢复。
# 静默 [30, 35)：第 30~34 分钟结算但静默，第 35 分钟（终点，非静默）先结算，
# 再按“当前状态 vs 最后一条通知（A=告警）核对”，补一条恢复通知。


def _open_alert(env):
    start(env, "0.5")
    put_many(env, range(0, 30), 10, 6)
    adv(env, 30)
    assert notif_rows(env) == [(29, "OK", "ALERT", "settle")]


def test_silence_end_during_fast_forward(env):
    _open_alert(env)
    put_many(env, range(30, 40), 10, 0)
    silence(env, 30, 35)
    assert state(env)["silence_active"] == 1
    adv(env, 10)
    # 第 30、31 分钟（静默内）状态已恢复但不发通知；第 35 分钟结算后补 1 条
    assert notif_rows(env) == [
        (29, "OK", "ALERT", "settle"),
        (35, "ALERT", "OK", "silence_end"),
    ]
    js = jmap(env)
    assert all(js[m]["alert_state"] == "OK" for m in range(30, 40))
    assert [js[m]["silenced"] for m in range(29, 36)] == [0, 1, 1, 1, 1, 1, 0]
    # 静默已到期，之后继续正常接警
    st = state(env)
    assert st["silence_active"] == 0 and st["silence_released"] == 0
    put_many(env, range(40, 66), 10, 6)
    adv(env, 26)  # 第 65 分钟 30 分钟窗 36~65 = 156/300=0.52 超阈值 -> 开警
    assert notif_rows(env)[-1] == (65, "OK", "ALERT", "settle")


def test_silence_end_no_notification_when_state_matches_last_notification(env):
    """静默内先恢复再开警，终点时当前状态 = 最后一条通知，不重复通知。"""
    _open_alert(env)  # 第 29 分钟开警，最后通知状态 = 告警
    put_many(env, range(30, 35), 10, 0)    # 静默内先恢复 OK
    put_many(env, range(35, 41), 10, 10)   # 第 37 分钟起再超阈值 -> 静默内回到告警
    silence(env, 30, 40)
    adv(env, 11)  # 结算 30~40，第 40 分钟为静默终点
    js = jmap(env)
    assert js[30]["alert_state"] == "OK"
    assert js[37]["alert_state"] == "ALERT"
    assert state(env)["alert_state"] == "ALERT"
    # 终点核对：当前告警 = 最后通知（第 29 分钟开警）-> 不重复通知
    assert notif_rows(env) == [(29, "OK", "ALERT", "settle")]
    assert state(env)["silence_active"] == 0
    # 之后接警恢复：41~45 分钟失败归零，第 43 分钟 5 分钟窗 39~43 降至 0.4
    # 且 30 分钟窗 14~43 亦未超阈值 -> 正常结算通知
    put_many(env, range(41, 46), 10, 0)
    adv(env, 5)
    assert notif_rows(env)[-1] == (43, "ALERT", "OK", "settle")


def test_silence_end_without_prior_notification_counts_as_ok(env):
    """从未通知时按正常算：静默期内转入告警，终点补一条开警。"""
    start(env, "0.5")
    put_many(env, range(0, 31), 10, 6)
    silence(env, 25, 30)
    assert state(env)["alert_state"] == "OK"
    adv(env, 31)  # 结算第 0~30 分钟
    # 第 29 分钟本应开警，但仍在静默 [25,30) 内 -> 不通知；
    # 第 30 分钟（终点）结算后按“从未通知=正常”核对，与告警不同 -> 补开警。
    # （须预录第 30 分钟数据，否则第 30 分钟因缺分钟判数据不足、状态保持正常。）
    assert notif_rows(env) == [(30, "OK", "ALERT", "silence_end")]
    assert jmap(env)[29]["silenced"] == 1 and jmap(env)[30]["silenced"] == 0


def test_silence_pauses_only_notifications(env):
    """静默期内：逐分钟判断照常写入，补录/更正/调阈值照常重算，当前分钟静默不追加通知。"""
    _open_alert(env)
    put_many(env, range(30, 36), 10, 0)
    silence(env, 30, 40)
    adv(env, 5)  # 结算 30~34，全部静默；当前状态已在第 30 分钟恢复但无通知
    st = state(env)
    assert st["alert_state"] == "OK" and st["now_minute"] == 34
    assert notif_rows(env) == [(29, "OK", "ALERT", "settle")]
    assert all(jmap(env)[m]["silenced"] == 1 for m in range(30, 35))
    # 更正第 29 分钟不影响当前状态；更正第 34 分钟使其开警 -> 当前状态变化但静默中
    put(env, 29, 10, 0)
    assert notif_rows(env) == [(29, "OK", "ALERT", "settle")]
    put(env, 34, 140, 100)  # 5 分钟窗 30~34 = 100/140≈0.714，30 分钟窗 5~34 = 250/390≈0.641
    assert state(env)["alert_state"] == "ALERT"
    assert notif_rows(env) == [(29, "OK", "ALERT", "settle")]  # 静默中不追加
    assert any(c["minute"] == 29 for c in changes(env))
    # 调阈值同理：在当前静默分钟内重算，不追加通知
    env.client.post("/threshold", data={"threshold": "0.9"}, follow_redirects=True)
    assert state(env)["alert_state"] == "OK"
    assert notif_rows(env) == [(29, "OK", "ALERT", "settle")]


def test_early_release_active_silence(env):
    _open_alert(env)
    put_many(env, range(30, 35), 10, 0)
    silence(env, 30, 40)
    adv(env, 5)  # 当前第 34 分钟，静默生效中，状态已恢复为 OK
    assert state(env)["alert_state"] == "OK"
    r = release(env)
    assert "补记一条恢复" in r.get_data(as_text=True)
    assert notif_rows(env) == [
        (29, "OK", "ALERT", "settle"),
        (34, "ALERT", "OK", "silence_release"),
    ]
    st = state(env)
    assert st["silence_active"] == 0 and st["silence_released"] == 1
    # 重复解除：不产生通知
    r = release(env)
    assert "没有生效中的静默" in r.get_data(as_text=True)
    assert len(notifications(env)) == 2
    # 解除后接警恢复：补录 35~39 分钟 10/10，第 37 分钟两窗重新超阈值 -> 正常通知
    put_many(env, range(35, 40), 10, 10)
    adv(env, 5)
    assert notif_rows(env)[-1] == (37, "OK", "ALERT", "settle")


def test_release_when_state_matches_last_notification(env):
    """解除时当前状态与最后一条通知一致：不记通知，仅恢复接警。"""
    _open_alert(env)
    put_many(env, range(30, 35), 10, 0)
    silence(env, 30, 40)
    adv(env, 5)
    # 静默中已恢复但最后通知仍是告警；再把它改回告警，解除时两者一致 -> 不记
    put(env, 34, 140, 100)  # 5 分钟窗 30~34 = 100/140≈0.714，30 分钟窗第 5~34 分钟也超阈值
    assert state(env)["alert_state"] == "ALERT"
    r = release(env)
    assert "未新增接警记录" in r.get_data(as_text=True)
    assert notif_rows(env) == [(29, "OK", "ALERT", "settle")]


def test_correction_and_release_interleaved(env):
    """更正与解除交错：解除按解除时的当前状态核对。"""
    _open_alert(env)
    put_many(env, range(30, 40), 10, 0)
    silence(env, 30, 40)
    adv(env, 5)  # 当前 34；静默中已恢复 OK
    put(env, 34, 100, 100)  # 5 分钟窗 30~34 = 106/140≈0.757，30 分钟窗 > 0.5
    # 30 分钟窗 5~34：5~29 为 150/250，30~33 为 0/40，34 为 100/100
    # = 250/390≈0.641 > 0.5 -> 当前状态转为告警，但静默中不通知
    assert state(env)["alert_state"] == "ALERT"
    assert notif_rows(env) == [(29, "OK", "ALERT", "settle")]
    release(env)
    # 最后一条通知为 ALERT，解除时当前也是 ALERT -> 不记通知
    assert len(notifications(env)) == 1
    # 解除后再更正使当前恢复 -> 正常追加一条
    put(env, 34, 100, 0)
    assert state(env)["alert_state"] == "OK"
    assert notif_rows(env)[-1] == (34, "ALERT", "OK", "correction")


def test_silence_validation(env):
    start(env, "0.5")
    adv(env, 10)  # 当前第 9 分钟
    # 起点须尚未结算
    r = silence(env, 9, 20)
    assert "静默起点须尚未结算" in r.get_data(as_text=True)
    # 终点须大于起点
    r = silence(env, 20, 20)
    assert "静默终点必须大于起点" in r.get_data(as_text=True)
    # 负数
    r = silence(env, -1, 20)
    assert "静默起点需在 0~" in r.get_data(as_text=True)
    assert state(env)["silence_start"] is None
    # 未开始演练不能预设
    env.client.post("/reset", follow_redirects=True)
    r = silence(env, 0, 5)
    assert "演练尚未开始" in r.get_data(as_text=True)
    # 已有待生效静默时不能重复预设
    start(env, "0.5")
    silence(env, 5, 10)
    r = silence(env, 11, 15)
    assert "已有一段待生效/生效中的静默" in r.get_data(as_text=True)
    # 静默生效前不能提前解除
    r = release(env)
    assert "尚未生效" in r.get_data(as_text=True)


def test_silence_survives_restart(env):
    """同一 DB 上重新创建应用（模拟重启）后静默设置延续。"""
    _open_alert(env)
    put_many(env, range(30, 40), 10, 0)
    silence(env, 30, 35)
    app2 = create_app(db_path=env.db)
    with app2.test_client() as c2:
        html = c2.get("/").get_data(as_text=True)
        assert "第 30~34 分钟" in html and "待生效" in html
        c2.post("/advance", data={"steps": 10}, follow_redirects=True)
    assert notif_rows(env)[-1] == (35, "ALERT", "OK", "silence_end")
    st = state(env)
    assert st["silence_active"] == 0 and st["silence_start"] == 30


def test_silence_pending_does_not_affect_minutes_before_start(env):
    """静默待生效时，起点之前的分钟仍正常结算与通知。"""
    _open_alert(env)  # 0~29 分钟 0.6，第 29 分钟开警
    put_many(env, range(30, 40), 10, 0)
    silence(env, 32, 37)
    assert state(env)["silence_active"] == 1
    adv(env, 2)  # 结算 30、31（起点前）：第 30 分钟恢复，正常通知
    assert notif_rows(env) == [
        (29, "OK", "ALERT", "settle"),
        (30, "ALERT", "OK", "settle"),
    ]
    assert all(jmap(env)[m]["silenced"] == 0 for m in range(30, 32))
    adv(env, 5)  # 结算 32~36，静默中
    assert len(notifications(env)) == 2
    assert all(jmap(env)[m]["silenced"] == 1 for m in range(32, 37))
    assert state(env)["silence_active"] == 1
    adv(env, 1)  # 第 37 分钟（终点）：先结算，状态与最后通知同为正常 -> 不补
    assert len(notifications(env)) == 2
    assert state(env)["silence_active"] == 0


def test_release_is_atomic(env):
    """解除静默时若写通知失败，静默状态、告警状态与通知一同回滚。"""
    _open_alert(env)
    put_many(env, range(30, 35), 10, 0)
    silence(env, 30, 40)
    adv(env, 5)
    before_state = state(env)
    before_notifs = notifications(env)

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated write failure")

    original = logic._add_notification
    logic._add_notification = boom
    try:
        with pytest.raises(RuntimeError):
            env.client.post("/silence/release", follow_redirects=True)
    finally:
        logic._add_notification = original
    assert state(env) == before_state
    assert notifications(env) == before_notifs
    # 事务回滚后仍可正常解除
    release(env)
    assert state(env)["silence_active"] == 0


def test_advance_is_atomic_across_silence(env):
    """快进跨静默终点时若写通知失败，分钟序号、判断、通知全部回滚。"""
    _open_alert(env)
    put_many(env, range(30, 40), 10, 0)
    silence(env, 30, 35)
    before_state = state(env)
    before_judgments = judgments(env)
    before_notifs = notifications(env)

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated write failure")

    original = logic._add_notification
    logic._add_notification = boom
    try:
        with pytest.raises(RuntimeError):
            env.client.post("/advance", data={"steps": 10}, follow_redirects=True)
    finally:
        logic._add_notification = original
    assert state(env) == before_state
    assert judgments(env) == before_judgments
    assert notifications(env) == before_notifs
    # 失败后重试成功
    adv(env, 10)
    assert notif_rows(env)[-1] == (35, "ALERT", "OK", "silence_end")


def test_schema_migrates_old_database(tmp_path):
    """旧版库（无静默列）启动时自动补列，且原有数据保留。"""
    import sqlite3 as _sqlite3

    path = str(tmp_path / "old.db")
    conn = _sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE state (id INTEGER PRIMARY KEY CHECK (id=1),
          started INTEGER NOT NULL DEFAULT 0, threshold REAL,
          now_minute INTEGER NOT NULL DEFAULT -1,
          alert_state TEXT NOT NULL DEFAULT 'OK');
        CREATE TABLE judgments (minute INTEGER PRIMARY KEY, status5 TEXT NOT NULL,
          req5 INTEGER, fail5 INTEGER, rate5 REAL, status30 TEXT NOT NULL,
          req30 INTEGER, fail30 INTEGER, rate30 REAL,
          decision TEXT NOT NULL, alert_state TEXT NOT NULL);
        INSERT INTO state VALUES (1, 1, 0.5, 2, 'ALERT');
        INSERT INTO judgments VALUES (2,'ok',1,1,1.0,'ok',1,1,1.0,'ALERT','ALERT');
        """
    )
    conn.commit()
    conn.close()
    app = create_app(db_path=path)
    assert app is not None
    with app.test_client() as client:
        html = client.get("/").get_data(as_text=True)
        assert "静默" in html
    row = q(SimpleNamespace(db=path), "SELECT silence_active FROM state WHERE id=1")[0]
    assert row["silence_active"] == 0
    jrow = q(SimpleNamespace(db=path), "SELECT silenced FROM judgments WHERE minute=2")[0]
    assert jrow["silenced"] == 0


def test_reset_clears_silence(env):
    start(env, "0.5")
    adv(env, 5)
    silence(env, 5, 10)
    assert state(env)["silence_active"] == 1
    env.client.post("/reset", follow_redirects=True)
    st = state(env)
    assert (st["silence_start"], st["silence_end"], st["silence_active"],
            st["silence_released"]) == (None, None, 0, 0)
