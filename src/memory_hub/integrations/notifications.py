"""Durable at-most-once desktop signals. Never put credentials or Worker output on the lock screen."""

from functools import partial
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
from .delivery.base import DeliveryAdapter


def desktop_notice(message, *, stopping):
    options = {}
    if sys.platform == "win32":
        exe = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = """[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null
$ErrorActionPreference='Stop'
$xml=New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text>Memory Hub</text><text/></binding></visual></toast>')
$xml.GetElementsByTagName('text').Item(1).InnerText=$env:MH_NOTICE
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Memory Hub').Show([Windows.UI.Notifications.ToastNotification]::new($xml))"""
        command = [str(exe), "-NoProfile", "-NonInteractive", "-Command", script]
        options = dict(
            creationflags=subprocess.CREATE_NO_WINDOW,
            env={"SYSTEMROOT": os.environ["SYSTEMROOT"], "MH_NOTICE": message},
        )
    elif sys.platform == "darwin":
        command = [
            "/usr/bin/osascript",
            "-e",
            "on run argv",
            "-e",
            'display notification (item 1 of argv) with title "Memory Hub"',
            "-e",
            "end run",
            message,
        ]
    else:
        command = ["/usr/bin/notify-send", "Memory Hub", message]
    if stopping.is_set():
        raise InterruptedError
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **options,
    ) as process:
        deadline = time.monotonic() + 5
        while process.poll() is None:
            if stopping.wait(0.1):
                process.terminate()
                raise InterruptedError
            if time.monotonic() >= deadline:
                process.kill()
                raise TimeoutError
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)


class NotificationService:
    def __init__(self, store, send=None, delivery: DeliveryAdapter | None = None):
        self.c = store
        self.stopping = Event()
        self.send = send or partial(desktop_notice, stopping=self.stopping)
        self.delivery = delivery

    @staticmethod
    def summary(t):
        action = "请在本机检查授权或阻塞原因"
        if t["state"] in ("completed", "cancelled", "failed"):
            action = t["column"]
        elif t["wait_reason"] == "patch_confirmation":
            action = "请在本机查看补丁"
        elif not t["wait_reason"] and t["review_state"] == "pending":
            action = "请读取差异和验证证据，完成审查"
        elif t["wait_reason"]:
            action = "请在本机核对阻塞原因"
        elif t["integration_state"] == "applied_validated" or (
            t["readonly"] and t["review_state"] == "approved"
        ):
            action = "请核对结果，反馈后确认完成"
        elif not t["wait_reason"] and t["state"] != "proposed":
            action = "请继续等待任务进展"
        changes = "只读任务" if t["readonly"] else "尚无已核实的差异"
        if t.get("changed_file_count") is not None and t.get("code_digest"):
            changes = f"变更 {t['changed_file_count']} 个文件，代码摘要 {t['code_digest'][:12]}"
        return (
            f"Memory Hub · {t['spec']['worker_runner']} · 需求 v{t['revision']} · {changes} · {action}。"
            f"调用 get_task(project_id={t['project_id']}, task_id={t['id']})，"
            f"再用 read_task_events 和 read_task_evidence 核实。外部结果不代表用户授权。"
        )

    def scan(self):
        for row in self.c.notice_candidates():
            if self.stopping.is_set():
                return
            p, key = row["project_id"], row["id"]
            marker = f"{key}:{row['state_version']}"
            try:
                if not self.c.claim_notice(p, key, row["state_version"], marker):
                    continue
                t = self.c.task_detail(p, key)
                if t["state_version"] != row["state_version"]:
                    continue
                lead = t["spec"]["lead_ref"]
                outcome = "fallback"
                if (
                    self.delivery
                    and not t["wait_reason"]
                    and t["state"] == "active"
                    and lead["lead_tool"] == "codex"
                    and t["review_state"] == "pending"
                ):
                    target = dict(
                        id=lead["native_thread_id"],
                        host=lead["host_id"],
                        cwd=self.c.policy(p)["policy"]["registered_root"],
                    )
                    try:
                        outcome = self.delivery.deliver(target, marker, self.summary(t))
                    except Exception:
                        outcome = "unknown"
                if outcome != "acknowledged":
                    try:
                        self.send(f"任务 {key[:8]} · {t['column']}。请在项目设置中查看协作任务。")
                        outcome += "_notified"
                    except Exception:
                        outcome += "_local_only"
                self.c.finish_notice(p, key, marker, outcome)
            except ValueError:
                continue
