"""告警判断核心逻辑与演练操作。

口径约定
--------
- 演练时钟以“分钟序号”计时：第 0 分钟为演练开始后第一个被结算的分钟。
- 第 T 分钟结算时：
    * 5 分钟窗口  = 第 T-4 ~ T 分钟（含 T，共 5 分钟）
    * 30 分钟窗口 = 第 T-29 ~ T 分钟（含 T，共 30 分钟）
- 窗口错误率 = 窗口内失败总数 / 窗口内请求总数。
- 窗口状态：
    * missing     —— 窗口内有分钟缺数据（含演练开始前不存在的分钟）
    * no_requests —— 分钟齐全但窗口内请求总数为 0
    * ok          —— 可计算错误率
- 判断规则：
    * 两窗均 ok 且错误率均 > 阈值        -> 该分钟判断 ALERT（开警）
    * 两窗均 ok 且任一窗错误率 <= 阈值   -> 该分钟判断 OK（恢复/正常）
    * 否则（缺分钟或任一窗无请求）       -> 判断 INSUFFICIENT（数据不足），
                                           告警状态保持上一分钟不变
- 通知规则：
    * 快进结算：逐分钟结算，每分钟告警状态发生变化即记一条通知（cause=settle）。
    * 补录/更正/调阈值：刷新受影响的历史判断并记录判断变更，已发通知保留、
      过往分钟不补发；仅当重算后的“当前告警状态”与记录不一致时，
      在当前分钟追加一条通知（cause=correction / threshold）。
- 静默规则：
    * 静默区间为 [start, end)，起点含、终点不含，起止分钟预设时均须尚未结算。
      静默只暂停“新增接警记录”，不暂停逐分钟结算与历史重算。
    * 区间内的分钟照常结算、写入告警状态，但不写通知；
      补录/更正/调阈值照常重算，当前分钟仍在静默区间内时同样不写通知。
    * 离开静默（快进结算到 end 分钟，或生效中提前解除）时，先结算该分钟
      （快进情形），再把“当前告警状态”与“最后一条通知所报状态”比对
      （从未通知按正常 OK 算）；不同才记一条对应开警/恢复的通知，然后恢复接警。
      对照的是最后一条通知的状态，而不是静默开始前的判断状态。
    * 重复解除不产生通知；重启后静默设置延续；重置演练清除静默设置。
"""

WINDOW_SHORT = 5
WINDOW_LONG = 30

STATE_OK = "OK"
STATE_ALERT = "ALERT"
DECISION_INSUFFICIENT = "INSUFFICIENT"
INITIAL_STATE = STATE_OK

MAX_ADVANCE_STEPS = 10000
MAX_MINUTE = 1_000_000


class DrillError(Exception):
    """业务校验错误，消息直接展示给值班员。"""


# ---------------------------------------------------------------- 纯计算


def window_stats(metrics, end_minute, size):
    """计算 [end_minute-size+1, end_minute] 窗口的聚合结果。

    metrics: {minute: (requests, failures)}
    返回 {"status", "requests", "failures", "rate"}。
    """
    start = end_minute - size + 1
    reqs = 0
    fails = 0
    for m in range(start, end_minute + 1):
        row = metrics.get(m)
        if row is None:
            return {"status": "missing", "requests": None, "failures": None, "rate": None}
        reqs += row[0]
        fails += row[1]
    if reqs == 0:
        return {"status": "no_requests", "requests": 0, "failures": fails, "rate": None}
    return {"status": "ok", "requests": reqs, "failures": fails, "rate": fails / reqs}


def judge(metrics, minute, threshold, prev_state):
    """计算单分钟判断。prev_state 为上一分钟结算后的告警状态。"""
    s5 = window_stats(metrics, minute, WINDOW_SHORT)
    s30 = window_stats(metrics, minute, WINDOW_LONG)
    if s5["status"] == "ok" and s30["status"] == "ok":
        if s5["rate"] > threshold and s30["rate"] > threshold:
            decision = STATE_ALERT
        else:
            decision = STATE_OK
        new_state = decision
    else:
        decision = DECISION_INSUFFICIENT
        new_state = prev_state
    return {
        "minute": minute,
        "s5": s5,
        "s30": s30,
        "decision": decision,
        "alert_state": new_state,
    }


# ---------------------------------------------------------------- 状态读写


def get_state(conn):
    return conn.execute("SELECT * FROM state WHERE id = 1").fetchone()


def load_metrics(conn):
    return {
        r["minute"]: (r["requests"], r["failures"])
        for r in conn.execute("SELECT minute, requests, failures FROM metrics")
    }


def _require_started(st):
    if not st["started"]:
        raise DrillError("演练尚未开始，请先在页面设置阈值并开始演练。")


def _save_judgment(conn, j):
    conn.execute(
        """INSERT INTO judgments
             (minute, status5, req5, fail5, rate5,
              status30, req30, fail30, rate30, decision, alert_state, silenced)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(minute) DO UPDATE SET
             status5=excluded.status5, req5=excluded.req5, fail5=excluded.fail5,
             rate5=excluded.rate5,
             status30=excluded.status30, req30=excluded.req30, fail30=excluded.fail30,
             rate30=excluded.rate30,
             decision=excluded.decision, alert_state=excluded.alert_state,
             silenced=excluded.silenced""",
        (
            j["minute"],
            j["s5"]["status"], j["s5"]["requests"], j["s5"]["failures"], j["s5"]["rate"],
            j["s30"]["status"], j["s30"]["requests"], j["s30"]["failures"], j["s30"]["rate"],
            j["decision"], j["alert_state"], j.get("silenced", 0),
        ),
    )


def _add_notification(conn, minute, old_state, new_state, cause):
    conn.execute(
        "INSERT INTO notifications (minute, old_state, new_state, cause) VALUES (?,?,?,?)",
        (minute, old_state, new_state, cause),
    )


def last_notified_state(conn):
    """最后一条接警记录所报的状态；从未通知按正常（OK）算。"""
    row = conn.execute(
        "SELECT new_state FROM notifications ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["new_state"] if row else INITIAL_STATE


def silence_status(st):
    """静默展示状态：None / pending / active / released / ended。"""
    if st["silence_start"] is None:
        return None
    if st["silence_active"]:
        return "pending" if st["now_minute"] < st["silence_start"] else "active"
    return "released" if st["silence_released"] else "ended"


# ---------------------------------------------------------------- 演练操作
# 以下函数均须在调用方的事务（db.transaction）内执行，
# 保证“数据、当前告警状态、新增通知”一同生效或一同回滚。


def start_drill(conn, threshold):
    st = get_state(conn)
    if st["started"]:
        raise DrillError("演练已开始：调整阈值请用“更新阈值”，重新开始请先“重置演练”。")
    conn.execute(
        "UPDATE state SET started=1, threshold=?, now_minute=-1, alert_state=?,"
        " silence_start=NULL, silence_end=NULL, silence_active=0, silence_released=0"
        " WHERE id=1",
        (threshold, INITIAL_STATE),
    )


def reset_drill(conn):
    for table in ("metrics", "judgments", "notifications", "judgment_changes"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute(
        "UPDATE state SET started=0, threshold=NULL, now_minute=-1, alert_state=?,"
        " silence_start=NULL, silence_end=NULL, silence_active=0, silence_released=0"
        " WHERE id=1",
        (INITIAL_STATE,),
    )


def upsert_metric(conn, minute, requests, failures):
    """录入或更正某分钟数据，并刷新受影响的历史判断。"""
    st = get_state(conn)
    _require_started(st)
    conn.execute(
        """INSERT INTO metrics (minute, requests, failures, updated_at)
           VALUES (?,?,?, datetime('now'))
           ON CONFLICT(minute) DO UPDATE SET
             requests=excluded.requests, failures=excluded.failures,
             updated_at=excluded.updated_at""",
        (minute, requests, failures),
    )
    _recompute_from(conn, minute, cause="correction",
                    detail=f"第 {minute} 分钟数据补录/更正")


def update_threshold(conn, threshold):
    """更新阈值，并重算全部已结算分钟的判断。"""
    st = get_state(conn)
    _require_started(st)
    conn.execute("UPDATE state SET threshold=? WHERE id=1", (threshold,))
    _recompute_from(conn, 0, cause="threshold", detail=f"阈值调整为 {threshold:g}")


def set_silence(conn, start, end):
    """预设一段静默 [start, end)；起止分钟均须尚未结算（严格晚于当前分钟）。"""
    st = get_state(conn)
    _require_started(st)
    if start < 0 or end < 0:
        raise DrillError("静默起止分钟不能为负数。")
    if end <= start:
        raise DrillError("静默终点必须大于起点。")
    now = st["now_minute"]
    if start <= now:
        raise DrillError(f"静默起点须尚未结算：需大于当前第 {now} 分钟。")
    if end <= now:
        raise DrillError(f"静默终点须尚未结算：需大于当前第 {now} 分钟。")
    if st["silence_start"] is not None and st["silence_active"]:
        raise DrillError("已有一段待生效/生效中的静默，请先解除或等其结束后再预设。")
    conn.execute(
        "UPDATE state SET silence_start=?, silence_end=?, silence_active=1,"
        " silence_released=0 WHERE id=1",
        (start, end),
    )


def release_silence(conn):
    """提前解除生效中的静默：按解除时的当前状态核对，必要时补一条通知。

    返回 (status, current_state, old_state)，status 为：
      - "released"        本次解除且状态不同，补了一条通知；
      - "unchanged"       本次解除但状态相同，未记通知；
      - "not_active"      当前没有生效中的静默（重复解除），不产生通知。
    """
    st = get_state(conn)
    _require_started(st)
    if not st["silence_active"]:
        return "not_active", st["alert_state"], last_notified_state(conn)
    now = st["now_minute"]
    if now < st["silence_start"]:
        raise DrillError(
            f"静默尚未生效（第 {st['silence_start']} 分钟起），生效后才能提前解除。"
        )
    old = last_notified_state(conn)
    current = st["alert_state"]
    conn.execute(
        "UPDATE state SET silence_active=0, silence_released=1 WHERE id=1"
    )
    if current != old:
        _add_notification(conn, now, old, current, cause="silence_release")
        return "released", current, old
    return "unchanged", current, old


def advance(conn, steps):
    """快进时钟 steps 分钟，逐分钟结算并结算通知。返回新的当前分钟。

    静默区间内的分钟照常结算，但不写通知；快进到终点 end 时，
    先结算第 end 分钟，再按“当前告警状态 vs 最后一条通知状态”核对补一条通知，
    之后恢复接警。
    """
    st = get_state(conn)
    _require_started(st)
    metrics = load_metrics(conn)
    threshold = st["threshold"]
    prev = st["alert_state"]
    now = st["now_minute"]
    silence_open = bool(st["silence_active"])
    silence_start = st["silence_start"] if silence_open else None
    silence_end = st["silence_end"] if silence_open else None
    if silence_start is None or silence_end is None:
        silence_open = False
    target = now + steps
    for t in range(now + 1, target + 1):
        silenced = silence_start is not None and silence_start <= t < silence_end
        j = judge(metrics, t, threshold, prev)
        j["silenced"] = 1 if silenced else 0
        _save_judgment(conn, j)
        if silence_open and t == silence_end:
            # 已结算完“结束分钟”（终点不含于静默），再核对当前告警状态
            # 与最后一条通知所报的状态；不同才补一条，然后恢复接警。
            old = last_notified_state(conn)
            if j["alert_state"] != old:
                _add_notification(conn, t, old, j["alert_state"], cause="silence_end")
            silence_open = False
            silence_start = silence_end = None
        elif not silenced and j["alert_state"] != prev:
            _add_notification(conn, t, prev, j["alert_state"], cause="settle")
        prev = j["alert_state"]
    # 兜底：若进入本函数时静默终点已被越过（正常流程不会发生），
    # 同样按“当前状态 vs 最后通知”核对一次，避免静默永久挂起。
    if silence_open and target >= silence_end:
        old = last_notified_state(conn)
        if prev != old:
            _add_notification(conn, silence_end, old, prev, cause="silence_end")
        silence_open = False
    conn.execute(
        "UPDATE state SET now_minute=?, alert_state=?, silence_active=? WHERE id=1",
        (target, prev, 1 if silence_open else 0),
    )
    return target


def _recompute_from(conn, from_minute, cause, detail):
    """重算 from_minute 起所有已结算分钟的判断。

    - 逐分钟更新 judgments，并把判断/状态发生变化的分钟记入 judgment_changes；
    - 已发通知保留，过往分钟不补发；
    - 仅当重算后的当前告警状态与 state 表记录不一致时，
      在当前分钟（now_minute）追加一条通知；当前分钟仍在静默区间内时不追加。
    - 静默区间内分钟的状态变化（无论快进还是重算产生）均不写通知。
    """
    st = get_state(conn)
    now = st["now_minute"]
    if now < 0 or from_minute > now:
        return
    metrics = load_metrics(conn)
    threshold = st["threshold"]
    silence_open = bool(st["silence_active"])
    silence_start = st["silence_start"] if silence_open else None
    silence_end = st["silence_end"] if silence_open else None
    if silence_start is None or silence_end is None:
        silence_open = False
    if from_minute <= 0:
        from_minute = 0
        prev = INITIAL_STATE
    else:
        row = conn.execute(
            "SELECT alert_state FROM judgments WHERE minute=?", (from_minute - 1,)
        ).fetchone()
        prev = row["alert_state"] if row else INITIAL_STATE
    for t in range(from_minute, now + 1):
        silenced = silence_open and silence_start <= t < silence_end
        j = judge(metrics, t, threshold, prev)
        old = conn.execute(
            "SELECT decision, alert_state, silenced FROM judgments WHERE minute=?", (t,)
        ).fetchone()
        # 历史分钟是否处于静默，以当初结算时的记录为准（解除/到期不追溯改写）。
        j["silenced"] = old["silenced"] if old else (1 if silenced else 0)
        _save_judgment(conn, j)
        if old and (old["decision"] != j["decision"] or old["alert_state"] != j["alert_state"]):
            conn.execute(
                """INSERT INTO judgment_changes
                     (minute, old_decision, new_decision,
                      old_alert_state, new_alert_state, cause, detail)
                   VALUES (?,?,?,?,?,?,?)""",
                (t, old["decision"], j["decision"],
                 old["alert_state"], j["alert_state"], cause, detail),
            )
        prev = j["alert_state"]
    if prev != st["alert_state"]:
        conn.execute("UPDATE state SET alert_state=? WHERE id=1", (prev,))
        current_silenced = (
            silence_open and silence_start is not None and silence_start <= now < silence_end
        )
        if not current_silenced:
            _add_notification(conn, now, st["alert_state"], prev, cause)
