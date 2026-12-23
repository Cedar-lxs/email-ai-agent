"""邮件及独立监控功能与Windows任务计划程序集成。"""

import subprocess
from datetime import datetime, timedelta


class WindowsTaskManager:
    """通过 Windows 任务计划程序管理定时收件和独立监控任务。"""

    # 执行一次收件流程的计划任务名，处理模式由应用设置决定。
    MAIL_TASK = "EmailAIAgentSemiAuto"
    # 独立监控任务名，便于收件进程停止后继续检查运行状态。
    MONITOR_TASK = "EmailAIAgentMonitor"

    def __init__(self, runner=None, interval_minutes=5, clock=None):
        """指定任务运行间隔，可替换命令执行器和本地时钟。"""
        # 调用 schtasks 和 PowerShell 的命令执行器。
        self.runner = runner or subprocess.run
        # 两项计划任务共用的执行间隔，单位为分钟，最小为 1。
        self.interval_minutes = max(1, int(interval_minutes))
        # 计算监控任务首次启动时刻所用的本地时钟。
        self.clock = clock or datetime.now

    @staticmethod
    def _kwargs():
        """捕获系统命令输出，按 GBK 解码并替换无法识别的字符。"""
        return {
            "capture_output": True,
            "text": True,
            "encoding": "gbk",
            "errors": "replace",
        }

    def _install_one(self, name, command, pythonw, script, start_time=None):
        """注册单个定时任务，设置工作目录并禁止同一任务并发启动多个实例。"""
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
        """依次安装收件与监控任务，返回任务名称及运行间隔。"""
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
        """分别删除两项计划任务，返回各自结果和总体成功标记。"""
        tasks = {}
        for name in (self.MAIL_TASK, self.MONITOR_TASK):
            result = self.runner(["schtasks", "/Delete", "/TN", name, "/F"], **self._kwargs())
            tasks[name] = result.returncode == 0
        return {"ok": all(tasks.values()), "tasks": tasks}
