"""Windows Task Scheduler integration for mail and independent monitoring."""

import subprocess
from datetime import datetime, timedelta


class WindowsTaskManager:
    MAIL_TASK = "EmailAIAgentSemiAuto"
    MONITOR_TASK = "EmailAIAgentMonitor"

    def __init__(self, runner=None, interval_minutes=5, clock=None):
        self.runner = runner or subprocess.run
        self.interval_minutes = max(1, int(interval_minutes))
        self.clock = clock or datetime.now

    @staticmethod
    def _kwargs():
        return {
            "capture_output": True,
            "text": True,
            "encoding": "gbk",
            "errors": "replace",
        }

    def _install_one(self, name, command, pythonw, script, start_time=None):
        task_command = f'"{pythonw}" "{script}" {command}'
        create_command = [
            "schtasks",
            "/Create",
            "/TN",
            name,
            "/TR",
            task_command,
            "/SC",
            "MINUTE",
            "/MO",
            str(self.interval_minutes),
            "/F",
        ]
        if start_time:
            create_command.extend(["/ST", start_time])
        created = self.runner(create_command, **self._kwargs())
        if created.returncode != 0:
            raise RuntimeError(created.stderr.strip() or created.stdout.strip())

        escaped_pythonw = str(pythonw).replace("'", "''")
        escaped_script = str(script).replace("'", "''")
        escaped_workdir = str(script.parent).replace("'", "''")
        escaped_name = name.replace("'", "''")
        # 计划任务使用项目目录解析相对路径。IgnoreNew 避免上轮未结束时启动第二个实例。
        settings = (
            "$action=New-ScheduledTaskAction "
            f"-Execute '{escaped_pythonw}' "
            f"-Argument '\"{escaped_script}\" {command}' "
            f"-WorkingDirectory '{escaped_workdir}';"
            f"Set-ScheduledTask -TaskName '{escaped_name}' -Action $action | Out-Null;"
            f"$task=Get-ScheduledTask -TaskName '{escaped_name}';"
            "$task.Settings.DisallowStartIfOnBatteries=$false;"
            "$task.Settings.StopIfGoingOnBatteries=$false;"
            "$task.Settings.StartWhenAvailable=$true;"
            "$task.Settings.Hidden=$true;"
            "$task.Settings.MultipleInstances='IgnoreNew';"
            "Set-ScheduledTask -InputObject $task | Out-Null"
        )
        configured = self.runner(
            ["powershell", "-NoProfile", "-Command", settings], **self._kwargs()
        )
        if configured.returncode != 0:
            raise RuntimeError(configured.stderr.strip() or configured.stdout.strip())

    def install_pair(self, pythonw, script):
        self._install_one(self.MAIL_TASK, "once", pythonw, script)
        # 监控任务延后两分钟启动，减少与首轮收信和写库操作重叠的机会。
        monitor_start = (self.clock() + timedelta(minutes=2)).strftime("%H:%M")
        self._install_one(
            self.MONITOR_TASK,
            "monitor",
            pythonw,
            script,
            start_time=monitor_start,
        )
        return {
            "ok": True,
            "tasks": [self.MAIL_TASK, self.MONITOR_TASK],
            "interval_minutes": self.interval_minutes,
        }

    def remove_pair(self):
        tasks = {}
        for name in (self.MAIL_TASK, self.MONITOR_TASK):
            result = self.runner(["schtasks", "/Delete", "/TN", name, "/F"], **self._kwargs())
            tasks[name] = result.returncode == 0
        return {"ok": all(tasks.values()), "tasks": tasks}
