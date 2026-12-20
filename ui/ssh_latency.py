"""Plan SSH quick checks by source and node, within one UI target generation."""


def failed_server_hint(names):
    """Show the affected SSH aliases without copying raw probe errors into a row."""
    preview = "、".join(names[:3])
    if len(names) > 3:
        preview += f" 等 {len(names)} 台"
    return f"{preview} 未连通"


class SSHLatencyPlan:
    def __init__(self, servers, nodes_by_key, previous, *, missing_only):
        from core import remote_proxy

        # The old aggregate alone cannot say which machine supplied a result.
        # Only a single-server scope can reuse it without source measurements.
        self._previous = {name: {} for name in servers}
        if len(servers) == 1:
            self._previous[servers[0]] = previous
        else:
            for key in nodes_by_key:
                for name, value in getattr(previous.get(key), "server_results", ()):
                    if name in self._previous and value.node_key == key:
                        self._previous[name][key] = value

        self.kept = {name: {} for name in servers}
        self.reused_failures = {}
        self.requests = {}
        for name, prior in self._previous.items():
            needed = nodes_by_key
            if missing_only and len(servers) > 1 and prior:
                saved = self.kept[name]
                for key, value in prior.items():
                    if not remote_proxy.proxy_node_latency_needs_test(value):
                        saved[key] = value
                        # A negative verdict is complete. Retain it for the
                        # final warning without scheduling another probe.
                        if not remote_proxy.proxy_node_latency_ok(value):
                            self.reused_failures[name] = self.reused_failures.get(name, 0) + 1
                if saved:
                    needed = {key: item for key, item in nodes_by_key.items() if key not in saved}
            if needed:
                self.requests[name] = needed
        self.count = sum(map(len, self.requests.values()))
        self.reused = sum(map(len, self.kept.values()))

    def display_value(self, name, key, result):
        from core import remote_proxy

        return remote_proxy.proxy_latency_after_retry(self._previous[name].get(key), result)

    def combined(self, returned):
        """Show retained and new verdicts, but never count retained ones as new probes."""
        combined = {name: dict(saved) for name, saved in self.kept.items()}
        for name, pending in self.requests.items():
            for key, value in (returned.get(name) or {}).items():
                if key in pending:
                    combined[name][key] = self.display_value(name, key, value)
        return combined
