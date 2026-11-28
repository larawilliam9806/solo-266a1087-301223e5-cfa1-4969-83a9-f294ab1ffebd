"""值班告警抑制台 —— 核心告警逻辑。

与 Web 框架完全解耦，便于单元测试。

概念模型：
- 依赖表 deps: dict[服务, set[上游服务]]，"A -> B" 表示 A 依赖 B，B 是 A 的上游。
- 服务状态 status: "ok" | "fault"。
- 通知去重 notified: 同一服务从故障到恢复（一个故障episode）最多通知一次，
  恢复时将其移出 notified，下一次故障可再次通知。

告警规则：
1. 服务故障时，沿依赖链（传递闭包）查找仍处于故障的上游：
   有 -> 暂缓通知（抑制）；没有 -> 立即通知。
2. 上游恢复后，为所有仍在故障且已无故障上游的服务补发通知。
3. 依赖表提交后先校验（必须无环），校验通过进入"待确认"状态；
   校验与待确认期间，告警仍按原表处理。
4. 确认换表时，按整份新表 + 当时的故障状态决定补发哪些通知；
   若换表失败（如确认时发现环），沿用原表，且本次换表不得留下任何通知。

交班回查（历史审计）
--------------------
只保留最近 HISTORY_LIMIT 次**成功**操作：故障上报、恢复上报、依赖表启用。
为遵守"不为每次操作保存整份依赖表或全站状态"的约束，历史采用紧凑表示：

- 每条记录只保存与该操作直接相关的信息：涉及服务、当时生效的表版本号、
  该服务当时的故障上游（仅故障上报）、实际发出的通知（服务+通知ID）。
- 依赖表按内容版本化（table_versions），同一版本全局限一份，记录只引用版本号；
  没有任何记录引用的版本会被清理。
- 被挤出窗口的记录逐条折叠进一个轻量"基线" baseline：仅保留窗口起点的
  故障集合、已通知集合与表版本，用于还原早于留存窗口的故障 episode。
- 回查时在锁内取快照后即释放锁，在快照上从基线回放，按每个操作**当时**的
  依赖表与故障状态解释；查询不阻塞并发的上报与换表。
- 通知有全局唯一 ID；清空收件箱只清收件箱，历史记录与通知 ID 仍可回查。
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field

STATUS_OK = "ok"
STATUS_FAULT = "fault"

REASON_FAULT = "fault"                      # 故障即时通知
REASON_UPSTREAM_RECOVERED = "upstream_recovered"  # 上游恢复补发
REASON_TABLE_SWITCH = "table_switch"        # 换表补发

# 历史操作类型
OP_FAULT = "fault"
OP_RECOVERY = "recovery"
OP_TABLE_SWITCH = "table_switch"

# 留存最近多少次成功的故障上报 / 恢复上报 / 依赖表启用
HISTORY_LIMIT = 200


class TableFormatError(ValueError):
    """依赖表文本格式错误。"""


# ---------------------------------------------------------------------------
# 依赖表解析与校验
# ---------------------------------------------------------------------------

def normalize_table(raw) -> dict[str, set[str]]:
    """把 {服务: [上游...]} 规范化为 dict[str, set[str]]，并补全所有被引用服务。"""
    deps: dict[str, set[str]] = {}
    if raw is None:
        return deps
    if not isinstance(raw, dict):
        raise TableFormatError("依赖表必须是 {服务: [上游...]} 的映射")
    for svc, ups in raw.items():
        svc = str(svc).strip()
        if not svc:
            raise TableFormatError("服务名不能为空")
        deps.setdefault(svc, set())
        if isinstance(ups, str) or not hasattr(ups, "__iter__"):
            raise TableFormatError(f"服务 {svc} 的上游必须是列表")
        for up in ups:
            up = str(up).strip()
            if not up:
                raise TableFormatError(f"服务 {svc} 存在空的上游名")
            deps[svc].add(up)
            deps.setdefault(up, set())
    return deps


def find_cycle(deps: dict[str, set[str]]) -> list[str] | None:
    """检测依赖图中的环。返回环路径（首尾相接）或 None。迭代式 DFS，避免递归深度限制。"""
    color: dict[str, int] = {}  # 缺省=白, 1=灰(在栈中), 2=黑(已完成)
    for start in deps:
        if color.get(start):
            continue
        color[start] = 1
        path = [start]
        stack = [(start, iter(sorted(deps.get(start, ()))))]
        while stack:
            node, it = stack[-1]
            descended = False
            for nxt in it:
                c = color.get(nxt, 0)
                if c == 1:  # 回边 -> 发现环
                    idx = path.index(nxt)
                    return path[idx:] + [nxt]
                if c == 0:
                    color[nxt] = 1
                    path.append(nxt)
                    stack.append((nxt, iter(sorted(deps.get(nxt, ())))))
                    descended = True
                    break
            if not descended:
                stack.pop()
                path.pop()
                color[node] = 2
    return None


def parse_table_text(text: str) -> dict[str, set[str]]:
    """解析用户提交的依赖表文本。

    支持两种格式：
    1. 行格式，每行一条：
         A -> B     表示 A 依赖 B（B 是 A 的上游）
         A          单独一行，声明一个无依赖服务
         # 开头为注释
    2. JSON：
         {"dependencies": {"A": ["B"]}}
         {"edges": [["A", "B"]]}
         或直接 {"A": ["B"]}
    """
    text = (text or "").strip()
    if not text:
        return {}

    data = None
    if text[0] in "{[":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TableFormatError(f"JSON 解析失败: {exc}") from exc

    if data is not None:
        if isinstance(data, dict) and "dependencies" in data:
            return normalize_table(data["dependencies"])
        if isinstance(data, dict) and "edges" in data:
            edges = data["edges"]
            if not isinstance(edges, list):
                raise TableFormatError("edges 必须是 [[A, B], ...] 列表")
            raw: dict[str, list[str]] = {}
            for edge in edges:
                if not isinstance(edge, (list, tuple)) or len(edge) != 2:
                    raise TableFormatError(f"非法的边: {edge!r}")
                a, b = str(edge[0]).strip(), str(edge[1]).strip()
                raw.setdefault(a, []).append(b)
            return normalize_table(raw)
        if isinstance(data, dict):
            return normalize_table(data)
        raise TableFormatError("无法识别的 JSON 结构，应为 dependencies/edges/直接映射")

    raw: dict[str, list[str]] = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "->" in line:
            a, b = (part.strip() for part in line.split("->", 1))
            if not a or not b:
                raise TableFormatError(f"第 {lineno} 行格式错误: {line!r}")
            raw.setdefault(a, []).append(b)
        else:
            raw.setdefault(line, [])
    return normalize_table(raw)


# ---------------------------------------------------------------------------
# 通知与历史记录的数据结构
# ---------------------------------------------------------------------------

@dataclass
class Notification:
    id: int
    service: str
    message: str
    reason: str
    ts: float


@dataclass(frozen=True)
class HistoryRecord:
    """一次成功操作的紧凑历史记录（不保存整份表或全站状态）。

    - op=fault:     service 为故障服务；fault_upstreams 为处理前其传递闭包内
                    仍故障的上游（空元组表示无故障上游）；notified 为处理后该
                    服务是否处于"已通知"；notification_id 为本次实际发出的通知。
    - op=recovery:  service 为恢复服务；notified 表示处理前它是否已通知；
                    notifications 为本次补发的 (服务, 通知ID) 列表。
    - op=table_switch: service 为 None；table_version 为启用后的新表版本；
                    notifications 为换表补发的 (服务, 通知ID) 列表。
    """

    seq: int
    op: str
    ts: float
    table_version: int
    service: str | None = None
    fault_upstreams: tuple[str, ...] = ()
    notified: bool = False
    notification_id: int | None = None
    notifications: tuple[tuple[str, int], ...] = field(default_factory=tuple)

def _freeze_table(deps: dict[str, set[str]]) -> dict[str, frozenset[str]]:
    return {svc: frozenset(ups) for svc, ups in deps.items()}


# ---------------------------------------------------------------------------
# 通知与告警中心
# ---------------------------------------------------------------------------

class AlertCenter:
    """告警中心：持有全部状态，所有操作都在锁内完成，保证换表等操作的原子性。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.status: dict[str, str] = {}
            self.active_table: dict[str, set[str]] = {}
            self.pending_table: dict[str, set[str]] | None = None
            self.notified: set[str] = set()
            self.inbox: list[Notification] = []
            self._next_id = 1

            # ---- 历史回查状态 ----
            self._next_hist_seq = 1
            self.history: deque[HistoryRecord] = deque()
            # 表版本库：版本号 -> 冻结的依赖表；空表为版本 0
            self._next_table_version = 1
            self.table_versions: dict[int, dict[str, frozenset[str]]] = {
                0: _freeze_table({}),
            }
            self._table_version = 0  # 当前生效表的版本号
            # 窗口基线：被挤出留存窗口的记录折叠后的状态（窗口起点之前的世界）
            self._baseline = {
                "faults": frozenset(),
                "notified": frozenset(),
                "table_version": 0,
                "seq": 0,
            }

    # ---- 内部工具（调用方须持锁） ----

    def _fault_upstreams(self, service: str, table: dict[str, set[str]]) -> set[str]:
        """沿依赖链（传递闭包）找出当前处于故障状态的上游（不含服务自身）。"""
        faults = {svc for svc, st in self.status.items() if st == STATUS_FAULT}
        return _fault_upstreams_in(service, table, faults)

    def _notify(self, service: str, reason: str) -> Notification | None:
        """发送通知；同一故障episode内已通知过则跳过。"""
        if service in self.notified:
            return None
        self.notified.add(service)
        note = Notification(
            id=self._next_id,
            service=service,
            message=f"服务 {service} 故障告警",
            reason=reason,
            ts=time.time(),
        )
        self._next_id += 1
        self.inbox.append(note)
        return note

    def _catch_up(self, table: dict[str, set[str]], reason: str) -> list[Notification]:
        """为所有仍在故障、未被通知且已无故障上游的服务补发通知。"""
        sent: list[Notification] = []
        for svc in sorted(self.status):
            if self.status[svc] != STATUS_FAULT or svc in self.notified:
                continue
            if self._fault_upstreams(svc, table):
                continue
            note = self._notify(svc, reason)
            if note is not None:
                sent.append(note)
        return sent

    def _register_table(self, deps: dict[str, set[str]]) -> int:
        """登记一份依赖表并返回其版本号（内容相同则复用既有版本）。"""
        frozen = _freeze_table(deps)
        for version, table in self.table_versions.items():
            if table == frozen:
                return version
        version = self._next_table_version
        self._next_table_version += 1
        self.table_versions[version] = frozen
        return version

    def _append_record(self, record: HistoryRecord) -> None:
        """追加历史记录并维持 HISTORY_LIMIT 上限；溢出记录折叠进基线。"""
        self.history.append(record)
        while len(self.history) > HISTORY_LIMIT:
            old = self.history.popleft()
            self._fold_into_baseline(old)
        self._prune_table_versions()

    def _fold_into_baseline(self, record: HistoryRecord) -> None:
        """把一条被淘汰的记录的效果折叠进窗口基线。"""
        faults = set(self._baseline["faults"])
        notified = set(self._baseline["notified"])
        if record.op == OP_FAULT:
            faults.add(record.service)
            if record.notified:
                notified.add(record.service)
        elif record.op == OP_RECOVERY:
            faults.discard(record.service)
            notified.discard(record.service)
            for svc, _nid in record.notifications:
                notified.add(svc)
        else:  # 换表只可能新增已通知服务
            for svc, _nid in record.notifications:
                notified.add(svc)
        self._baseline = {
            "faults": frozenset(faults),
            "notified": frozenset(notified),
            "table_version": record.table_version,
            "seq": record.seq,
        }

    def _prune_table_versions(self) -> None:
        """清理没有任何留存记录（含基线与当前表）引用的表版本。"""
        used = {self._baseline["table_version"], self._table_version}
        used.update(record.table_version for record in self.history)
        for version in list(self.table_versions):
            if version not in used:
                del self.table_versions[version]

    # ---- 故障 / 恢复上报 ----

    def report_fault(self, service: str) -> dict:
        service = (service or "").strip()
        if not service:
            return {"ok": False, "error": "服务名不能为空"}
        with self._lock:
            self.status[service] = STATUS_FAULT
            bad = sorted(self._fault_upstreams(service, self.active_table))
            note = None
            if not bad:
                note = self._notify(service, REASON_FAULT)
            record = HistoryRecord(
                seq=self._next_hist_seq,
                op=OP_FAULT,
                ts=time.time(),
                table_version=self._table_version,
                service=service,
                fault_upstreams=tuple(bad),
                notified=service in self.notified,
                notification_id=note.id if note else None,
            )
            self._next_hist_seq += 1
            self._append_record(record)
            return {
                "ok": True,
                "service": service,
                "notified": note is not None,
                "suppressed_by": bad,
                "seq": record.seq,
            }

    def report_recovery(self, service: str) -> dict:
        service = (service or "").strip()
        if not service:
            return {"ok": False, "error": "服务名不能为空"}
        with self._lock:
            was_notified = service in self.notified
            self.status[service] = STATUS_OK
            # 故障episode结束，下次故障可重新通知
            self.notified.discard(service)
            # 上游恢复后，为仍在故障且已无故障上游的服务补发
            notes = self._catch_up(self.active_table, REASON_UPSTREAM_RECOVERED)
            record = HistoryRecord(
                seq=self._next_hist_seq,
                op=OP_RECOVERY,
                ts=time.time(),
                table_version=self._table_version,
                service=service,
                notified=was_notified,
                notifications=tuple((n.service, n.id) for n in notes),
            )
            self._next_hist_seq += 1
            self._append_record(record)
            return {
                "ok": True,
                "recovered": service,
                "catch_up": [n.service for n in notes],
                "notifications": [asdict(n) for n in notes],
                "seq": record.seq,
            }

    # ---- 依赖表：提交校验 -> 待确认 -> 确认启用 ----

    def submit_table(self, text: str) -> dict:
        """校验并暂存依赖表。校验/待确认期间告警仍按原表处理。"""
        try:
            deps = parse_table_text(text)
        except TableFormatError as exc:
            return {"ok": False, "error": str(exc)}
        cycle = find_cycle(deps)
        if cycle:
            return {"ok": False, "error": "依赖表存在环，拒绝提交", "cycle": cycle}
        with self._lock:
            self.pending_table = deps
            return {
                "ok": True,
                "services": len(deps),
                "edges": sum(len(v) for v in deps.values()),
                "message": "校验通过，待确认启用（期间告警仍按原表处理）",
            }

    def confirm_table(self) -> dict:
        """确认启用待确认的依赖表。

        成功：按整份新表 + 当前故障状态计算补发通知，然后原子切换，并记入历史。
        失败：沿用原表，本次换表不做任何状态变更（不留通知、不留历史）。
        """
        with self._lock:
            if self.pending_table is None:
                return {"ok": False, "error": "没有待确认的依赖表"}
            candidate = self.pending_table

            # 确认时再次校验；失败则沿用原表，且不做任何状态变更（不留通知）
            cycle = find_cycle(candidate)
            if cycle:
                self.pending_table = None
                return {"ok": False, "error": "依赖表存在环，启用失败，已沿用原表", "cycle": cycle}

            # 先算后改：按新表与当时的故障状态决定补发对象
            targets = [
                svc
                for svc in sorted(self.status)
                if self.status[svc] == STATUS_FAULT
                and svc not in self.notified
                and not self._fault_upstreams(svc, candidate)
            ]

            # 原子提交：换表 + 补发 + 记历史
            new_version = self._register_table(candidate)
            self.active_table = candidate
            self.pending_table = None
            self._table_version = new_version
            for svc in candidate:
                self.status.setdefault(svc, STATUS_OK)
            notes = [n for n in (self._notify(svc, REASON_TABLE_SWITCH) for svc in targets)
                     if n is not None]
            record = HistoryRecord(
                seq=self._next_hist_seq,
                op=OP_TABLE_SWITCH,
                ts=time.time(),
                table_version=new_version,
                notifications=tuple((n.service, n.id) for n in notes),
            )
            self._next_hist_seq += 1
            self._append_record(record)
            return {
                "ok": True,
                "message": "新依赖表已启用",
                "catch_up": [n.service for n in notes],
                "notifications": [asdict(n) for n in notes],
                "table_version": new_version,
                "seq": record.seq,
            }

    def discard_pending_table(self) -> dict:
        with self._lock:
            had = self.pending_table is not None
            self.pending_table = None
            return {"ok": True, "discarded": had}

    # ---- 收件箱与状态快照 ----

    def clear_inbox(self) -> dict:
        """清空收件箱；历史记录独立留存，回查不受影响。"""
        with self._lock:
            n = len(self.inbox)
            self.inbox.clear()
            return {"ok": True, "cleared": n}

    def snapshot(self) -> dict:
        with self._lock:
            services = []
            for name in sorted(self.status):
                entry = {
                    "name": name,
                    "status": self.status[name],
                    "notified": name in self.notified,
                }
                if self.status[name] == STATUS_FAULT and name not in self.notified:
                    entry["suppressed_by"] = sorted(
                        self._fault_upstreams(name, self.active_table)
                    )
                services.append(entry)
            return {
                "services": services,
                "active_table": {k: sorted(v) for k, v in sorted(self.active_table.items())},
                "active_table_version": self._table_version,
                "pending_table": (
                    {k: sorted(v) for k, v in sorted(self.pending_table.items())}
                    if self.pending_table is not None
                    else None
                ),
                "inbox": [asdict(n) for n in reversed(self.inbox)],
                "history_retained": len(self.history),
                "history_limit": HISTORY_LIMIT,
            }

    # ---- 交班回查 ----

    def history_snapshot(self) -> dict:
        """在锁内取一份不可变快照；后续回放与解释均在锁外完成，不阻塞上报/换表。

        快照只包含紧凑数据：记录、窗口基线、被引用的表版本，不含全站状态。
        """
        with self._lock:
            return {
                "records": [asdict(r) for r in self.history],
                "baseline": {
                    "faults": sorted(self._baseline["faults"]),
                    "notified": sorted(self._baseline["notified"]),
                    "table_version": self._baseline["table_version"],
                    "seq": self._baseline["seq"],
                },
                "tables": {
                    version: {svc: sorted(ups) for svc, ups in sorted(table.items())}
                    for version, table in sorted(self.table_versions.items())
                },
                "limit": HISTORY_LIMIT,
                "next_seq": self._next_hist_seq,
                "taken_at": time.time(),
            }

    def query_history(self, service: str | None = None) -> dict:
        """受理一次回查：以受理时刻的快照为准，解释故障 episode 与最近操作。"""
        service = (service or "").strip() or None
        snapshot = self.history_snapshot()
        return build_history_view(snapshot, service)


# ---------------------------------------------------------------------------
# 纯函数：在快照上回放并构造回查视图（不依赖 AlertCenter，便于单测）
# ---------------------------------------------------------------------------

def _fault_upstreams_in(service: str, table: dict, faults: set[str]) -> set[str]:
    """按给定依赖表与故障集合，求 service 传递闭包内仍故障的上游（不含自身）。

    注意即使 service 本身故障，也只统计其上游：服务不能被自己抑制，
    否则沿故障链的中间节点会永远无法通知。
    """
    seen: set[str] = {service}
    bad: set[str] = set()
    stack = list(table.get(service, ()))  # table 可能不含该服务（旧表中未声明）
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        if node in faults:
            bad.add(node)
        stack.extend(table.get(node, ()))
    return bad


def _replay_moments(snapshot: dict) -> list[dict]:
    """从基线逐条回放记录，产出每个操作处理前/后的故障与已通知集合。"""
    tables: dict[int, dict[str, set[str]]] = {
        int(v): {svc: set(ups) for svc, ups in table.items()}
        for v, table in snapshot["tables"].items()
    }
    faults: set[str] = set(snapshot["baseline"]["faults"])
    notified: set[str] = set(snapshot["baseline"]["notified"])
    active_version = snapshot["baseline"]["table_version"]

    moments: list[dict] = []
    for raw in snapshot["records"]:
        record = HistoryRecord(**raw)
        table_before = tables[active_version]
        table_after = tables[record.table_version]
        before_faults, before_notified = set(faults), set(notified)

        if record.op == OP_FAULT:
            faults.add(record.service)
            if record.notified:
                notified.add(record.service)
        elif record.op == OP_RECOVERY:
            faults.discard(record.service)
            notified.discard(record.service)
            for svc, _nid in record.notifications:
                notified.add(svc)
        else:
            active_version = record.table_version
            for svc, _nid in record.notifications:
                notified.add(svc)

        moments.append({
            "record": record,
            "table_before": table_before,
            "table_after": table_after,
            "before_faults": before_faults,
            "after_faults": set(faults),
            "before_notified": before_notified,
            "after_notified": set(notified),
        })
    return moments


def _new_episode(service: str, *, missing_beginning: bool) -> dict:
    return {
        "service": service,
        "missing_beginning": missing_beginning,
        "recovered": False,
        "start_seq": None,
        "end_seq": None,
        "start_ts": None,
        "end_ts": None,
        "trigger_seq": None,
        "trigger_op": None,
        "trigger_ts": None,
        "trigger_notification_id": None,
        "timeline": [],
    }


def _trigger_of(record: HistoryRecord, service: str) -> tuple[bool, int | None]:
    """该记录是否为 service 实际发出了通知。"""
    if record.op == OP_FAULT:
        if record.service == service and record.notification_id is not None:
            return True, record.notification_id
        return False, None
    for svc, nid in record.notifications:
        if svc == service:
            return True, nid
    return False, None


def _entry(record: HistoryRecord, *, ups_before, ups_after,
           triggered: bool, notification_id, notified_after: bool) -> dict:
    return {
        "seq": record.seq,
        "op": record.op,
        "ts": record.ts,
        "actor_service": record.service,
        "table_version": record.table_version,
        "upstreams_before": sorted(ups_before),
        "upstreams_after": sorted(ups_after),
        "triggered": triggered,
        "notification_id": notification_id,
        "notified": notified_after,
        "stored_fault_upstreams": list(record.fault_upstreams),
    }


def build_service_episodes(snapshot: dict, service: str) -> list[dict]:
    """把某个服务的故障按 episode 分组，并按当时依赖/故障状态解释每一步。"""
    moments = _replay_moments(snapshot)
    baseline_faults = set(snapshot["baseline"]["faults"])
    baseline_notified = set(snapshot["baseline"]["notified"])

    episodes: list[dict] = []
    open_episode = None
    # 故障早于留存窗口：标出缺失的开头
    if service in baseline_faults:
        open_episode = _new_episode(service, missing_beginning=True)
        open_episode["notified_before_first_record"] = service in baseline_notified

    for moment in moments:
        record: HistoryRecord = moment["record"]
        is_own_fault = record.op == OP_FAULT and record.service == service
        is_own_recovery = record.op == OP_RECOVERY and record.service == service

        if is_own_fault:
            if open_episode is None:
                open_episode = _new_episode(service, missing_beginning=False)
                open_episode["notified_before_first_record"] = False
            # 起点固定为该 episode 在窗口内的第一条故障上报（重复上报不覆盖）
            if open_episode["start_seq"] is None:
                open_episode["start_seq"] = record.seq
                open_episode["start_ts"] = record.ts
            ups_before = _fault_upstreams_in(
                service, moment["table_before"], moment["before_faults"])
            ups_after = _fault_upstreams_in(
                service, moment["table_after"], moment["after_faults"])
            triggered, nid = _trigger_of(record, service)
            open_episode["timeline"].append(_entry(
                record, ups_before=ups_before, ups_after=ups_after,
                triggered=triggered, notification_id=nid,
                notified_after=service in moment["after_notified"]))
            if triggered and open_episode["trigger_seq"] is None:
                open_episode["trigger_seq"] = record.seq
                open_episode["trigger_op"] = record.op
                open_episode["trigger_ts"] = record.ts
                open_episode["trigger_notification_id"] = nid

        elif is_own_recovery:
            if open_episode is None:
                # 没有对应故障记录的恢复：窗口之外已开始且基线也未知，忽略
                continue
            ups_before = _fault_upstreams_in(
                service, moment["table_before"], moment["before_faults"])
            ups_after = _fault_upstreams_in(
                service, moment["table_after"], moment["after_faults"])
            triggered, nid = _trigger_of(record, service)
            open_episode["timeline"].append(_entry(
                record, ups_before=ups_before, ups_after=ups_after,
                triggered=triggered, notification_id=nid,
                notified_after=service in moment["after_notified"]))
            if triggered and open_episode["trigger_seq"] is None:
                open_episode["trigger_seq"] = record.seq
                open_episode["trigger_op"] = record.op
                open_episode["trigger_ts"] = record.ts
                open_episode["trigger_notification_id"] = nid
            open_episode["recovered"] = True
            open_episode["end_seq"] = record.seq
            open_episode["end_ts"] = record.ts
            episodes.append(open_episode)
            open_episode = None

        elif open_episode is not None:
            # 其他服务的故障上报与本服务无关（不会改变本服务的故障上游），跳过
            if record.op == OP_FAULT:
                continue
            # 他人恢复 / 换表：只在故障上游发生变化或实际触发本服务通知时入时间线
            ups_before = _fault_upstreams_in(
                service, moment["table_before"], moment["before_faults"])
            ups_after = _fault_upstreams_in(
                service, moment["table_after"], moment["after_faults"])
            triggered, nid = _trigger_of(record, service)
            if ups_before != ups_after or triggered:
                open_episode["timeline"].append(_entry(
                    record, ups_before=ups_before, ups_after=ups_after,
                    triggered=triggered, notification_id=nid,
                    notified_after=service in moment["after_notified"]))
                if triggered and open_episode["trigger_seq"] is None:
                    open_episode["trigger_seq"] = record.seq
                    open_episode["trigger_op"] = record.op
                    open_episode["trigger_ts"] = record.ts
                    open_episode["trigger_notification_id"] = nid

    if open_episode is not None:
        episodes.append(open_episode)  # 仍在故障中

    episodes.sort(key=lambda ep: ep["start_seq"] or snapshot["baseline"]["seq"],
                  reverse=True)
    return episodes


def build_recent_records(snapshot: dict) -> list[dict]:
    """最近操作记录（最新在前），供页面列出故障/恢复/换表上报。"""
    recent = []
    for raw in reversed(snapshot["records"]):
        record = HistoryRecord(**raw)
        item = {
            "seq": record.seq,
            "op": record.op,
            "ts": record.ts,
            "service": record.service,
            "table_version": record.table_version,
            "fault_upstreams": list(record.fault_upstreams),
            "notified": record.notified,
            "notification_id": record.notification_id,
            "notifications": [{"service": s, "notification_id": n}
                              for s, n in record.notifications],
        }
        recent.append(item)
    return recent


def build_history_view(snapshot: dict, service: str | None = None) -> dict:
    """组装回查接口的完整视图。每次调用都基于一份独立快照（受理时记录为准）。"""
    moments = _replay_moments(snapshot)
    services = set(snapshot["baseline"]["faults"])
    for moment in moments:
        record = moment["record"]
        if record.service is not None:
            services.add(record.service)

    records = snapshot["records"]
    view = {
        "ok": True,
        "query_service": service,
        "taken_at": snapshot["taken_at"],
        "limit": snapshot["limit"],
        "retained": len(records),
        "window": {
            "first_seq": records[0]["seq"] if records else None,
            "last_seq": records[-1]["seq"] if records else None,
            "baseline_seq": snapshot["baseline"]["seq"],
        },
        "services": sorted(services),
        "recent": build_recent_records(snapshot),
        "episodes": None,
    }
    if service is not None:
        view["episodes"] = build_service_episodes(snapshot, service)
    return view
