"""Shared user-facing choices; saved routing values remain unchanged."""

from typing import NamedTuple

DEFAULT_PROFILE = "默认代理线路"
DIRECT_PROFILE = "直连（不经过代理）"
DEFAULT_CUSTOM_PROFILE = "继承自定义默认线路"
ORIGINAL_RULES = "沿用原规则（不单独分流）"
RESUME_ROUTE = "恢复之前的线路"


def node_connections(nodes):
    """Map each display key to its first alias, scoped to one cached subscription."""
    return {node["key"]: node.get("alias_of") or node["key"] for node in nodes}


class PoolSummary(NamedTuple):
    selected: int
    missing: int
    connections: int

    @property
    def aliases(self):
        return self.selected - self.missing - self.connections

    @property
    def label(self):
        if not self.connections:
            return "自选候选已失效"
        if self.connections == 1:
            return "仅 1 条连接 · 暂无备用"
        if self.aliases or self.missing:
            return f"自选 {self.selected} 项 · {self.connections} 条连接"
        return f"自选 {self.selected} 个候选 · 顺序切换"


def summarize_pool(keys, connections):
    """Count selected connections, independent of filtering or selection order."""
    present = [connections[key] for key in keys if key in connections]
    return PoolSummary(len(keys), len(keys) - len(present), len(set(present)))
