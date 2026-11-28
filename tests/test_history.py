"""交班回查（历史审计）测试，逐条对应需求：

- 保留最近 200 次成功的故障上报 / 恢复上报 / 依赖表启用；
- 按每个操作当时的依赖与故障状态解释，标出实际触发通知的操作；
- 清空收件箱后仍可回查；
- 故障早于留存窗口时标出缺失开头，并显示首条记录处理前是否已通知；
- 查询以受理时的快照为准，查询期间可继续上报与换表；
- 历史不为每次操作保存整份依赖表或全站状态（紧凑表示）。
"""
import time

import pytest

from app.alert_core import (
    HISTORY_LIMIT,
    OP_FAULT,
    OP_RECOVERY,
    OP_TABLE_SWITCH,
    AlertCenter,
    build_history_view,
    build_service_episodes,
)


@pytest.fixture
def center():
    """已启用依赖表 web->db, cache->db, db->disk 的告警中心。"""
    c = AlertCenter()
    assert c.submit_table("web -> db\ncache -> db\ndb -> disk")["ok"]
    assert c.confirm_table()["ok"]
    c.clear_inbox()
    return c


def _ep(center, service):
    return center.query_history(service)["episodes"]


# ----------------------------------------------------------- episode 与触发标记

def test_episode_records_suppression_and_trigger(center):
    center.report_fault("db")     # 立即通知
    center.report_fault("web")    # 被 db 抑制
    center.report_recovery("db")  # 补发 web

    eps = _ep(center, "web")
    assert len(eps) == 1
    ep = eps[0]
    assert ep["recovered"] is False           # web 自身尚未恢复
    assert ep["missing_beginning"] is False
    # 时间线：web 故障（暂缓）-> db 恢复（实际触发 web 通知）
    ops = [t["op"] for t in ep["timeline"]]
    assert OP_FAULT in ops and OP_RECOVERY in ops
    fault_entry = next(t for t in ep["timeline"] if t["op"] == OP_FAULT)
    assert fault_entry["triggered"] is False
    assert fault_entry["stored_fault_upstreams"] == ["db"]
    trigger = next(t for t in ep["timeline"] if t["triggered"])
    assert trigger["op"] == OP_RECOVERY
    assert trigger["actor_service"] == "db"
    assert ep["trigger_op"] == OP_RECOVERY
    assert ep["trigger_notification_id"] == trigger["notification_id"]


def test_fault_without_upstream_triggers_on_fault_entry(center):
    center.report_fault("disk")
    ep = _ep(center, "disk")[0]
    assert ep["trigger_op"] == OP_FAULT
    first = ep["timeline"][0]
    assert first["triggered"] is True
    assert first["upstreams_before"] == []


def test_timeline_explains_with_table_and_state_at_that_moment(center):
    center.report_fault("db")
    center.report_fault("web")          # 抑制，故障上游 [db]
    # 换表：web 不再依赖 db -> 换表补发 web
    center.submit_table("web\ncache -> db\ndb -> disk")
    center.confirm_table()

    ep = _ep(center, "web")[0]
    # 换表条目：处理前故障上游 [db]，处理后无故障上游，且实际触发
    switch = next(t for t in ep["timeline"] if t["op"] == OP_TABLE_SWITCH)
    assert switch["upstreams_before"] == ["db"]
    assert switch["upstreams_after"] == []
    assert switch["triggered"] is True
    assert ep["trigger_op"] == OP_TABLE_SWITCH


def test_upstream_change_is_shown_for_other_service_recovery(center):
    center.report_fault("disk")
    center.report_fault("db")      # 被 disk 抑制
    center.report_fault("web")     # 传递抑制：disk（db 也故障）
    center.report_recovery("disk") # disk 恢复，但 db 仍故障 -> web 仍被 db 抑制
    eps = _ep(center, "web")
    ep = eps[0]
    rec = next(t for t in ep["timeline"] if t["op"] == OP_RECOVERY and t["actor_service"] == "disk")
    assert rec["triggered"] is False
    assert set(rec["upstreams_before"]) == {"db", "disk"}
    assert rec["upstreams_after"] == ["db"]


def test_multiple_episodes_separated_by_recovery(center):
    center.report_fault("web")
    center.report_recovery("web")
    center.report_fault("web")
    eps = _ep(center, "web")
    assert len(eps) == 2
    # 最新的 episode 在前；第二个 episode 仍在故障中
    assert eps[0]["recovered"] is False
    assert eps[1]["recovered"] is True
    assert eps[0]["start_seq"] > eps[1]["start_seq"]
    # 每个 episode 各自触发一次通知
    assert all(ep["trigger_op"] == OP_FAULT for ep in eps)


def test_repeated_fault_reports_stay_in_one_episode(center):
    center.report_fault("web")
    center.report_fault("web")
    center.report_fault("web")
    eps = _ep(center, "web")
    assert len(eps) == 1
    assert len(eps[0]["timeline"]) == 3
    assert eps[0]["trigger_seq"] == eps[0]["timeline"][0]["seq"]


# ----------------------------------------------------------- 收件箱清空后仍可查

def test_history_survives_inbox_clear(center):
    center.report_fault("db")
    center.report_fault("web")
    center.report_recovery("db")  # 补发 web
    note_id = _ep(center, "web")[0]["trigger_notification_id"]
    assert note_id is not None

    cleared = center.clear_inbox()
    assert cleared["cleared"] >= 2
    assert center.inbox == []

    ep = _ep(center, "web")[0]
    assert ep["trigger_notification_id"] == note_id  # 通知 ID 仍可回查
    assert center.query_history()["retained"] == 4


# ----------------------------------------------------------- 只记录成功操作

def test_only_successful_operations_are_recorded():
    # 用全新中心，避免夹具里启用初始依赖表产生的换表记录
    c = AlertCenter()
    c.report_fault("")                 # 失败：空服务名
    c.submit_table("a -> b\nb -> a")   # 失败：有环
    c.submit_table("web")              # 待确认不算启用
    view = c.query_history()
    assert view["retained"] == 0
    c.confirm_table()
    assert c.query_history()["retained"] == 1
    assert c.query_history()["recent"][0]["op"] == OP_TABLE_SWITCH


# ----------------------------------------------------------- 200 条上限与基线

def test_history_is_capped_at_200_records(center):
    # 制造超过 200 次成功操作
    for i in range(120):
        center.report_fault("svc")
        center.report_recovery("svc")
    assert len(center.history) == HISTORY_LIMIT
    view = center.query_history()
    assert view["retained"] == HISTORY_LIMIT
    seqs = [r["seq"] for r in view["recent"]]
    assert seqs == sorted(seqs, reverse=True)  # 最新在前
    assert view["window"]["first_seq"] == seqs[-1]


def test_old_episode_is_marked_missing_beginning(center):
    # 让 disk 故障并长期不恢复，把它的故障上报挤出窗口
    center.report_fault("disk")   # 立即通知（窗口最早记录之一）
    # 每次 churn 产生 2 条记录；循环到 disk 的故障记录（seq=2）刚好被挤出
    for i in range(HISTORY_LIMIT // 2):
        center.report_fault("churn")
        center.report_recovery("churn")
    assert len(center.history) == HISTORY_LIMIT

    eps = _ep(center, "disk")
    assert len(eps) == 1
    ep = eps[0]
    assert ep["missing_beginning"] is True
    assert ep["recovered"] is False
    # disk 在首条留存记录处理之前已经通知过
    assert ep["notified_before_first_record"] is True
    assert ep["trigger_seq"] is None  # 窗口内没有再为 disk 触发通知


def test_missing_beginning_shows_not_notified(center):
    # disk 故障但被更早故障的上游抑制：先让 disk 依赖一个更底层服务
    c = AlertCenter()
    c.submit_table("disk -> array")
    c.confirm_table()
    c.clear_inbox()
    c.report_fault("array")
    c.report_fault("disk")  # 被 array 抑制，未通知
    for i in range(HISTORY_LIMIT // 2):
        c.report_fault("churn")
        c.report_recovery("churn")

    ep = _ep(c, "disk")[0]
    assert ep["missing_beginning"] is True
    assert ep["notified_before_first_record"] is False

    # array 在窗口内恢复 -> disk 补发，episode 补上触发标记
    c.report_recovery("array")
    ep = _ep(c, "disk")[0]
    assert ep["missing_beginning"] is True
    assert ep["trigger_op"] == OP_RECOVERY
    assert ep["trigger_notification_id"] is not None


def test_recovered_old_episode_disappears_gracefully(center):
    center.report_fault("web")
    center.report_recovery("web")
    for i in range(HISTORY_LIMIT):
        center.report_fault("churn")
        center.report_recovery("churn")
    # 整个 episode 都在窗口之外，回查不应报错也不应出现该 episode
    assert _ep(center, "web") == []
    assert "web" not in center.query_history()["services"]


# ----------------------------------------------------------- 查询快照不阻塞写入

def test_query_uses_snapshot_at_acceptance_time(center):
    center.report_fault("db")
    center.report_fault("web")  # 抑制
    snap = center.history_snapshot()

    # 快照受理之后再发生的操作不得出现在基于该快照的视图里
    center.report_recovery("db")
    view = build_history_view(snap, "web")
    ep = view["episodes"][0]
    assert ep["trigger_seq"] is None  # 快照里还没有补发
    # 实时回查能看到补发
    assert _ep(center, "web")[0]["trigger_op"] == OP_RECOVERY


def test_concurrent_writes_during_query_keep_history_consistent(center):
    import threading

    errors = []

    def writer():
        try:
            for i in range(300):
                center.report_fault("w")
                center.report_recovery("w")
                if i % 25 == 0:
                    center.submit_table("w\ndb")
                    center.confirm_table()
        except Exception as exc:  # pragma: no cover - 并发正确性守卫
            errors.append(exc)

    t = threading.Thread(target=writer)
    t.start()
    deadline = time.time() + 10
    while t.is_alive() and time.time() < deadline:
        center.query_history("w")
        center.history_snapshot()
    t.join()
    assert not errors
    assert len(center.history) <= HISTORY_LIMIT
    # 基线与留存记录回放后应得到自洽的当前状态
    view = center.query_history()
    assert view["retained"] == len(center.history)


# ----------------------------------------------------------- 紧凑表示约束

def test_records_do_not_store_full_table_or_sitewide_state(center):
    center.report_fault("db")
    center.report_fault("web")
    center.submit_table("web\ndb\ncache")
    center.confirm_table()

    record = center.history[-1]
    # 换表记录只引用版本号，不内联整份表
    assert isinstance(record.table_version, int)
    # 故障记录只存本服务的故障上游集合，不存全站状态
    fault_rec = next(r for r in center.history if r.op == OP_FAULT and r.service == "web")
    assert tuple(fault_rec.fault_upstreams) == ("db",)
    assert not hasattr(fault_rec, "status")

    # 表版本按内容去重：同一张表重复启用复用版本号
    before = center._table_version
    center.submit_table("web\ndb\ncache")
    center.confirm_table()
    assert center._table_version == before
    # 没有记录引用的表版本会被清理
    center.submit_table("web -> db")
    center.confirm_table()
    center.submit_table("web\ndb\ncache")
    center.confirm_table()
    used = {center._baseline["table_version"], center._table_version}
    used.update(r.table_version for r in center.history)
    assert set(center.table_versions) == used


def test_snapshot_is_immutable_copy(center):
    center.report_fault("web")
    snap = center.history_snapshot()
    center.report_recovery("web")
    # 快照中的集合不会被后续操作改写
    assert snap["records"][-1]["op"] == OP_FAULT
    assert isinstance(snap["baseline"]["faults"], list)


# ----------------------------------------------------------- Flask API

def test_history_http_endpoint():
    from app import create_app

    client = create_app(AlertCenter()).test_client()
    client.post("/api/table/submit", json={"text": "web -> db"})
    client.post("/api/table/confirm")
    client.post("/api/fault", json={"service": "db"})
    client.post("/api/fault", json={"service": "web"})

    r = client.get("/api/history").get_json()
    assert r["ok"] and r["retained"] == 3
    assert "web" in r["services"]

    r = client.get("/api/history?service=web").get_json()
    ep = r["episodes"][0]
    assert ep["service"] == "web"
    assert ep["missing_beginning"] is False
    assert any(t["stored_fault_upstreams"] == ["db"] for t in ep["timeline"])
