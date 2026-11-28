"""核心告警逻辑测试，逐条对应需求。"""
import pytest

from app.alert_core import (
    AlertCenter,
    REASON_FAULT,
    REASON_TABLE_SWITCH,
    REASON_UPSTREAM_RECOVERED,
    TableFormatError,
    find_cycle,
    parse_table_text,
)


@pytest.fixture
def center():
    """已启用依赖表 web->db, cache->db, db->disk 的告警中心。"""
    c = AlertCenter()
    assert c.submit_table("web -> db\ncache -> db\ndb -> disk")["ok"]
    assert c.confirm_table()["ok"]
    c.clear_inbox()
    return c


def inbox_services(c: AlertCenter):
    return [n.service for n in c.inbox]


# ---------------------------------------------------------------- 故障上报

def test_fault_without_upstream_notifies(center):
    r = center.report_fault("web")
    assert r["notified"] is True
    assert inbox_services(center) == ["web"]
    assert center.inbox[0].reason == REASON_FAULT


def test_fault_with_fault_upstream_is_suppressed(center):
    center.report_fault("db")
    r = center.report_fault("web")
    assert r["notified"] is False
    assert r["suppressed_by"] == ["db"]
    assert inbox_services(center) == ["db"]  # 只有 db 的通知


def test_fault_upstream_is_transitive(center):
    # disk 故障 -> db 被抑制 -> web 沿链找到传递上游 disk/db
    center.report_fault("disk")
    r = center.report_fault("web")
    assert r["notified"] is False
    assert set(r["suppressed_by"]) == {"disk"}
    center.report_fault("db")
    r = center.report_fault("cache")
    assert set(r["suppressed_by"]) == {"db", "disk"}


def test_unknown_service_has_no_upstream_and_notifies(center):
    r = center.report_fault("newbie")
    assert r["notified"] is True


# ---------------------------------------------------------------- 恢复与补发

def test_recovery_triggers_catch_up(center):
    center.report_fault("db")
    center.report_fault("web")     # 被抑制
    center.report_fault("cache")   # 被抑制
    r = center.report_recovery("db")
    assert set(r["catch_up"]) == {"web", "cache"}
    assert center.inbox[-1].reason == REASON_UPSTREAM_RECOVERED


def test_catch_up_waits_until_all_upstreams_recovered(center):
    # web 依赖 db 和 cache（换一张表）
    c = AlertCenter()
    c.submit_table("web -> db\nweb -> cache")
    c.confirm_table()
    c.report_fault("db")
    c.report_fault("cache")
    c.report_fault("web")          # 被抑制
    r = c.report_recovery("db")    # cache 仍故障 -> 不补发
    assert r["catch_up"] == []
    r = c.report_recovery("cache") # 全部上游恢复 -> 补发 web
    assert r["catch_up"] == ["web"]


def test_recovery_of_unrelated_service_does_not_notify(center):
    center.report_fault("db")
    center.report_fault("web")     # 被抑制
    r = center.report_recovery("cache")  # cache 本来就没故障
    assert "web" not in r["catch_up"]


# ------------------------------------------------------- 每episode最多通知一次

def test_at_most_one_notification_per_episode(center):
    center.report_fault("web")
    center.report_fault("web")     # 重复上报
    center.report_fault("web")
    assert inbox_services(center) == ["web"]


def test_suppressed_then_catch_up_notifies_only_once(center):
    center.report_fault("db")
    center.report_fault("web")     # 抑制
    center.report_recovery("db")   # 补发 web
    center.report_recovery("disk") # 再次触发补发扫描
    assert inbox_services(center).count("web") == 1


def test_new_episode_after_recovery_notifies_again(center):
    center.report_fault("web")
    center.report_recovery("web")
    center.report_fault("web")     # 新的故障episode
    assert inbox_services(center) == ["web", "web"]


# ---------------------------------------------------------------- 依赖表校验

def test_cycle_table_rejected_at_submit():
    c = AlertCenter()
    r = c.submit_table("a -> b\nb -> c\nc -> a")
    assert r["ok"] is False
    assert r["cycle"][0] == r["cycle"][-1]  # 环路径首尾相接
    assert c.pending_table is None
    assert c.confirm_table()["ok"] is False  # 无待确认表


def test_self_loop_is_cycle():
    assert find_cycle(parse_table_text("a -> a")) == ["a", "a"]


def test_invalid_format_rejected():
    c = AlertCenter()
    assert c.submit_table("a -> ")["ok"] is False
    assert c.submit_table("{not json")["ok"] is False


def test_parse_json_forms():
    assert parse_table_text('{"dependencies": {"a": ["b"]}}') == {"a": {"b"}, "b": set()}
    assert parse_table_text('{"edges": [["a", "b"]]}') == {"a": {"b"}, "b": set()}
    assert parse_table_text('{"a": ["b"]}') == {"a": {"b"}, "b": set()}


def test_parse_line_format_with_comments_and_standalone():
    deps = parse_table_text("# 注释\na -> b\n\nsolo\n")
    assert deps == {"a": {"b"}, "b": set(), "solo": set()}


# ------------------------------------------- 校验/待确认期间告警仍按原表处理

def test_pending_table_does_not_affect_alerts(center):
    # 提交一份"web 无上游"的新表但不确认
    assert center.submit_table("web\ndb")["ok"]
    center.report_fault("db")
    r = center.report_fault("web")  # 仍按原表：web 上游 db 故障 -> 抑制
    assert r["notified"] is False
    assert r["suppressed_by"] == ["db"]


def test_failed_submission_keeps_previous_pending(center):
    assert center.submit_table("web")["ok"]
    assert center.submit_table("x -> y\ny -> x")["ok"] is False
    # 上一份待确认表未被破坏
    assert center.pending_table == {"web": set()}


# ---------------------------------------------------------------- 确认换表

def test_confirm_switch_catch_up_by_new_table(center):
    center.report_fault("db")
    center.report_fault("web")      # 原表下被抑制
    center.report_fault("cache")    # 原表下被抑制
    # 新表：web 不再依赖 db；cache 仍依赖 db
    assert center.submit_table("web\ncache -> db\ndb")["ok"]
    r = center.confirm_table()
    assert r["ok"] is True
    assert r["catch_up"] == ["web"]          # 只有 web 在新表下无故障上游
    assert center.inbox[-1].reason == REASON_TABLE_SWITCH
    # 换表后告警按新表
    assert center.active_table == {"web": set(), "cache": {"db"}, "db": set()}


def test_confirm_switch_uses_fault_state_at_that_moment(center):
    center.report_fault("db")
    center.report_fault("web")     # 抑制
    center.submit_table("web\ndb")
    center.report_recovery("db")   # 确认前 db 恢复 -> web 已被补发
    center.report_fault("db")      # db 再次故障
    r = center.confirm_table()
    # web 已通知过（本episode），换表不重复补发
    assert r["catch_up"] == []
    assert inbox_services(center).count("web") == 1


def test_failed_switch_keeps_old_table_and_leaves_no_notification(center):
    center.report_fault("db")
    center.report_fault("web")     # 抑制
    assert center.submit_table("web\ndb")["ok"]
    inbox_before = list(center.inbox)
    # 模拟确认时表被破坏出环（正常流程进不来，直接注入验证失败路径）
    center.pending_table = {"web": {"db"}, "db": {"web"}}
    r = center.confirm_table()
    assert r["ok"] is False
    assert "cycle" in r
    # 沿用原表：web 仍被 db 抑制；本次换表没有留下任何通知
    assert center.active_table == {"web": {"db"}, "cache": {"db"}, "db": {"disk"}, "disk": set()}
    assert center.inbox == inbox_before
    assert center.pending_table is None
    # 原表逻辑继续生效：db 恢复后仍应补发 web
    center.report_recovery("db")
    assert "web" in inbox_services(center)


def test_confirm_without_pending_fails():
    assert AlertCenter().confirm_table()["ok"] is False


def test_discard_pending(center):
    center.submit_table("web")
    assert center.discard_pending_table()["discarded"] is True
    assert center.confirm_table()["ok"] is False


# ---------------------------------------------------------------- Flask API

def test_http_end_to_end():
    from app import create_app

    client = create_app(AlertCenter()).test_client()
    assert client.get("/").status_code == 200

    r = client.post("/api/table/submit", json={"text": "web -> db"})
    assert r.status_code == 200 and r.get_json()["ok"]
    assert client.post("/api/table/confirm").get_json()["ok"]

    assert client.post("/api/fault", json={"service": "db"}).get_json()["notified"]
    r = client.post("/api/fault", json={"service": "web"}).get_json()
    assert r["suppressed_by"] == ["db"]

    r = client.post("/api/recovery", json={"service": "db"}).get_json()
    assert r["catch_up"] == ["web"]

    st = client.get("/api/state").get_json()
    assert {n["service"] for n in st["inbox"]} == {"db", "web"}

    # 环表被 API 拒绝
    r = client.post("/api/table/submit", json={"text": "a -> b\nb -> a"})
    assert r.status_code == 400

    assert client.post("/api/fault", json={"service": ""}).status_code == 400
