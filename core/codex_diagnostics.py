"""Explicit, read-only Codex checks. Never switch nodes or repair settings."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from core import remote_proxy
from core.codex_remote_runtime import runtime_command
from core.redaction import redact_sensitive_text


_API = "OpenAI API"
_CHAT = "ChatGPT 出口"
_COMPACT = remote_proxy.REMOTE_CODEX_COMPACT_PROBE_LABEL
_TARGETS = tuple(t for t in remote_proxy.REMOTE_AI_STABILITY_TARGETS if t[0] in {_API, _CHAT})
_LABELS = (_API, _CHAT, _COMPACT)
_TIMEOUT = 8


@dataclass(frozen=True)
class Check:
    label: str
    status: str
    note: str

    @property
    def title(self):
        return "对话压缩路径" if self.label == _COMPACT else self.label


@dataclass(frozen=True)
class Report:
    checks: tuple[Check, ...]

    @property
    def ready(self):
        # Never infer success from a partial transport-only response.
        return (all(item.status in {"通过", "提示"} for item in self.checks)
                and all([item.status for item in self.checks if item.label == label] == ["通过"]
                        for label in ("代理端口", *_LABELS, "CLI 登录")))


def unavailable():
    return Report((Check("诊断任务", "失败", "未取得结果，请检查连接后重试。"),))


def format_reports(reports):
    ready = sum(report.ready for _, report in reports)
    failed = sum(any(c.status == "失败" for c in report.checks) for _, report in reports)
    severity = ("error" if not reports or failed == len(reports) else
                "success" if ready == len(reports) else "warning")
    summary = f"Codex 诊断完成 · {ready}/{len(reports)} 台预检通过" if reports else "未收到 Codex 诊断结果"
    if len(reports) == 1 and not ready:
        issue = next((c for c in reports[0][1].checks if c.status not in {"通过", "提示"}), None)
        if issue:
            summary = f"Codex 诊断 · 请检查 {issue.title}"
    lines = [summary]
    for name, report in reports:
        title = " ".join(redact_sensitive_text(str(name)).split())[:80]
        verdict = "预检通过" if report.ready else "需要检查"
        lines.append(f"\n【{title}】" + (verdict if len(reports) > 1 else ""))
        # Put the actionable findings above the routine successes in multi-host reports.
        for item in sorted(report.checks, key=lambda c: c.status in {"通过", "提示"}):
            lines.append(f"  {item.status}  ·  {item.title}    {item.note}")
    lines.extend(("", "仅检测官方入口。匿名请求的预期 401 表示服务正常响应，不表示账号过期。",
                  "未验证令牌有效期、第三方 API、模型权限或真实长会话。未修改代理和登录配置。"))
    return summary, "\n".join(lines), severity


def _login_check(state):
    if state == "present":
        return Check("CLI 登录", "通过", "CLI 检测到凭据，未验证在线授权。")
    if state == "unconfirmed":
        return Check("CLI 登录", "待确认", "未确认登录，请在目标终端运行 codex login status，核对账号或 API 配置。")
    return Check("CLI 登录", "未验证", "当前环境找不到可用的 Codex CLI 或检查超时。")


def _proxy_check(label, state):
    if state == "match":
        return Check(label, "通过", "指向预期代理端口。")
    if state == "absent":
        return Check(label, "提示", "未发现相关进程，打开对应远程窗口后可重测。")
    message = {
        "bypass": "NO_PROXY 可能让 OpenAI 或 ChatGPT 绕过代理，请检查排除列表。",
        "other": "代理端口不一致。请核对设置，保存工作后重连。",
        "missing": "没有 HTTPS_PROXY 或 ALL_PROXY，请核对客户端是否使用独立代理。",
        "mixed": "多个进程使用的代理不一致，请保存工作后重连对应远程窗口。",
    }.get(state)
    if not message:
        return Check(label, "未验证", "无法读取该项，不能确认代理是否已生效。")
    return Check(label, "待确认", message)


def _network_check(label, item):
    if item is None:
        return Check(label, "未验证", "结果缺失或重复，请重新诊断。")
    # Remote text and exceptions can contain full URLs, credentials or shell
    # banners. Only emit recognized status codes and bounded timings.
    detail = str(item.detail)
    status = re.search(r"\bHTTP ([1-5][0-9]{2})(?![0-9])", detail)
    code = getattr(item, "status", None) or (int(status[1]) if status else None)
    elapsed = item.elapsed_ms or 0
    time = f" · {elapsed} ms" if 0 < elapsed < 600000 else ""
    if item.ok and code == (200 if label == _CHAT else 401):
        note = "出口响应符合预期" if label == _CHAT else (
            "128 KiB 合成请求收到完整响应" if label == _COMPACT else "收到预期的匿名认证响应")
        return Check(label, "通过", note + time)
    if code == 429:
        return Check(label, "待确认", "HTTP 429 限流，请稍后重试，暂不切换节点。")
    if code == 403:
        reason = "HTTP 403，请检查服务访问限制和分流线路。"
    elif "loc=HK" in detail and label == _CHAT:
        reason = "出口为香港，不符合当前自动选线策略，请核对 Codex 线路。"
    elif "截断" in detail or "Content-Length" in detail or "不完整" in detail:
        reason = "响应不完整，请检查代理传输稳定性。"
    elif any(s in detail.lower() for s in ("timeout", "timed out", "超时", "截止时间")):
        reason = "连接或读取超时，请检查节点延迟。"
    elif any(s in detail.lower() for s in ("certificate", "ssl", "tls", "证书")):
        reason = "TLS 握手或证书校验失败，请检查系统时间和代理证书。"
    elif code:
        reason = f"HTTP {code}，响应不符合预期，请检查服务状态和线路。"
    else:
        reason = "代理未返回有效响应，请检查节点及目标分流。"
    return Check(label, "失败", reason)


def _listener_check(state, port):
    if state == "match":
        return Check("代理端口", "通过", f"受管进程正在监听 {port}。")
    if state == "closed":
        return Check("代理端口", "失败", f"受管端口 {port} 未监听，请检查代理运行状态。")
    if state == "other":
        return Check("代理端口", "待确认", f"端口 {port} 由其他进程监听，请检查是否有端口冲突。")
    return Check("代理端口", "未验证", "无法确认本工具的代理正在运行，请先检查代理状态。")


def _skip_network():
    return Check("服务与压缩路径", "未执行", "未通过其他代理或直连发送请求。")


def _remote_probes(client, port):
    command = remote_proxy._build_probe_command(port, _TIMEOUT, strict=True, targets=_TARGETS)
    try:
        code, stdout, _ = remote_proxy.ssh_manager.execute_command_with_status(
            client, command, timeout=3 * _TIMEOUT + 5, log_command=False, max_output_bytes=8192,
        )
    except Exception:
        return [Check("服务预检", "未验证", "SSH 中断或远端探测超时，请重试。")]
    if code != 0 or "probe-mode\tcurl" in stdout.splitlines():
        return [Check("服务预检", "未验证", "未收到完整的服务响应，请检查远端 python3。")]
    results = remote_proxy._parse_remote_probe_output(stdout)
    checks = []
    for label in _LABELS:
        matches = [item for item in results if item.label == label]
        checks.append(_network_check(label, matches[0] if len(matches) == 1 else None))
    if any(item.label not in _LABELS for item in results):
        checks.append(Check("服务预检", "待确认", "收到未知探测结果，请重试。"))
    return checks


def diagnose_remote(server_name):
    from core import remote_config

    port = 7890
    try:
        profile, client = remote_proxy._connect_ssh(server_name, timeout=8, max_retries=1)
    except Exception:
        return Report((Check("SSH", "失败", "无法连接，请检查目标地址、用户和 SSH 登录状态。"),))
    directory = str(getattr(profile, "remote_codex_dir", "") or "").strip().replace("\\", "/").rstrip("/")
    if directory in remote_config._DEFAULT_CODEX_DIR_ALIASES:
        directory = ""
    try:
        code, output, _ = remote_proxy.ssh_manager.execute_command_with_status(
            client, runtime_command(port, directory), timeout=14, log_command=False, max_output_bytes=4096,
        )
        if code == 127:
            return Report((Check("远端环境", "未验证", "需要 python3 才能核对运行进程和服务响应。"),
                           _skip_network()))
        raw, = [line for line in output.splitlines() if line.startswith("codex-runtime\t")]
        data = json.loads(raw.partition("\t")[2])
        if code or not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            raise ValueError("invalid diagnostic result")
    except Exception:
        return Report((Check("SSH", "未验证", "远端环境读取失败，请确认 SSH 会话及 Linux 运行环境。"),
                       _skip_network()))
    checks = [_listener_check(data.get("listener"), port)]
    if data.get("listener") == "match":
        checks.extend(_remote_probes(client, port))
    else:
        checks.append(_skip_network())
    checks.extend((_proxy_check("VS Code 扩展宿主", data.get("extension")),
                   _proxy_check("Codex 进程", data.get("app")), _login_check(data.get("login"))))
    if data.get("home") == "other":
        checks.append(Check("登录目录", "待确认", "Codex 进程和 CLI 的 CODEX_HOME 不同，请核对远端用户与工作区。"))
    return Report(tuple(checks))


def _windows_listener(port, pid):
    # Check the listening PID rather than connecting to a port a different
    # proxy might now own. Do not depend on the localized LISTENING text.
    command = Path(os.environ["SystemRoot"]) / "System32" / "netstat.exe"
    result = subprocess.run([str(command), "-ano", "-p", "tcp"], capture_output=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=4)
    if result.returncode != 0:
        return "unknown"
    addresses = {f"127.0.0.1:{port}", f"0.0.0.0:{port}"}
    owners = set()
    for line in result.stdout.decode("ascii", "replace").splitlines():
        fields = line.split()
        if len(fields) >= 5 and fields[0] == "TCP" and fields[1] in addresses and fields[2] == "0.0.0.0:0":
            owners.add(fields[-1])
    if not owners:
        return "closed"
    return "match" if owners == {str(pid)} else "other"


def _local_listener():
    from core import local_proxy

    port = local_proxy.DEFAULT_LOCAL_MIXED_PORT
    try:
        # _load_state may quarantine a damaged file. This check never repairs it.
        state = json.loads(local_proxy.LOCAL_PROXY_STATE_PATH.read_text(encoding="utf-8"))
        port = remote_proxy._normalize_port(state.get("mixed_port") or port, "本机代理端口")
        pid = local_proxy._read_pid()
        if (pid and local_proxy._is_managed_mihomo_pid(pid, state=state)
                and local_proxy._applied_local_config_matches(
                    state, local_proxy._managed_local_config_path(state), port, pid=pid)):
            return port, _windows_listener(port, pid)
    except (OSError, ValueError, AttributeError, TypeError, KeyError, subprocess.SubprocessError):
        pass
    return port, "unknown"


def _local_login():
    # Resolve only from absolute PATH directories, never from a project folder.
    for folder in os.get_exec_path():
        if not os.path.isabs(folder):
            continue
        binary = shutil.which(os.path.join(folder, "codex"))
        if not binary:
            continue
        try:
            result = subprocess.run([binary, "login", "status"], cwd=Path.home(), timeout=5,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return "present" if result.returncode == 0 else "unconfirmed"
        except (OSError, subprocess.SubprocessError):
            break
    return "unknown"


def _local_settings(port):
    from core import local_proxy, persistent_env, vscode_parser

    try:
        get = persistent_env._local_user_env_value_strict
        proxies = {str(get(key) or "").strip().lower().rstrip("/") for key in ("HTTPS_PROXY", "ALL_PROXY")} - {""}
        bypass = {s.strip().lower().partition(":")[0] for s in (get("NO_PROXY") or "").split(",")}
        if "*" in bypass or any(s.lstrip("*.") in {"api.openai.com", "openai.com", "chatgpt.com"} for s in bypass):
            env = "bypass"
        elif not proxies:
            env = "missing"
        else:
            env = "match" if proxies <= {local_proxy._proxy_url(port), f"http://localhost:{port}"} else "other"
    except OSError:
        env = "unknown"
    try:
        settings = vscode_parser.read_vscode_settings()
        vscode = "match" if local_proxy._local_vscode_proxy_matches(settings, port) else "other"
    except (ValueError, OSError):
        vscode = "unknown"
    return [_proxy_check("用户环境变量", env), _proxy_check("VS Code 已保存设置", vscode)]


def _local_probe(label, proxy):
    from core import local_proxy

    if label == _COMPACT:
        result = local_proxy._probe_codex_compact_transport_quality(proxy, timeout=_TIMEOUT, attempts=1)
        if not result.attempts:
            return Check(label, "未执行", "检测已取消。")
        if result.ok and result.successes == result.attempts == 1:
            return Check(label, "通过", f"128 KiB 合成请求收到完整响应 · {result.median_ms or 0} ms")
        return _network_check(label, remote_proxy.RemoteAIProxyProbeResult(label, False, result.detail))
    result = local_proxy._probe_url_through_proxy(proxy, label, dict(_TARGETS)[label], timeout=_TIMEOUT)
    return _network_check(label, result)


def diagnose_local():
    from core import local_proxy

    port, state = _local_listener()
    checks = [_listener_check(state, port)]
    if state != "match":
        return Report((*checks, _skip_network()))
    proxy = local_proxy._proxy_url(port)
    with ThreadPoolExecutor(max_workers=4) as executor:
        jobs = {label: executor.submit(_local_probe, label, proxy) for label in _LABELS}
        login = executor.submit(_local_login)
        for label, job in jobs.items():
            try:
                checks.append(job.result())
            except Exception:
                checks.append(_network_check(label, None))
        checks.extend(_local_settings(port))
        checks.append(_login_check(login.result()))
    checks.append(Check("设置范围", "提示", "只核对已保存设置。已有窗口可能仍使用旧环境，请保存工作后重开。"))
    return Report(tuple(checks))
