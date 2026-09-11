#!/usr/bin/env python3
import os
import sys
import time
import subprocess
import threading
import shlex
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional, Iterator, Tuple

class Color(str, Enum):
    NC = '\033[0m'
    GREEN = '\033[0;32m'
    RED = '\033[0;31m'

    def __str__(self) -> str:
        return self.value

@dataclass(frozen=True)
class FileInfo:
    source_dir: str
    file_name: str

    @property
    def local_path(self) -> str:
        return os.path.join(self.source_dir, self.file_name)

@dataclass(frozen=True)
class MachineInfo:
    user: str
    password: str
    host: str

    @property
    def ssh_target(self) -> str:
        return f"{self.user}@{self.host}"

@dataclass(frozen=True)
class JumpInfo:
    user: str
    password: str
    host: str

    @property
    def ssh_target(self) -> str:
        return f"{self.user}@{self.host}"

@dataclass(frozen=True)
class Task:
    machine: MachineInfo
    target: str
    files: List[FileInfo]
    jump: Optional[JumpInfo] = None

@dataclass(frozen=True)
class TargetJob:
    machine: MachineInfo
    jump: Optional[JumpInfo]
    paths: List[str]
    files: Optional[List[FileInfo]] = None

    def iter_tasks(self, default_files: List[FileInfo]) -> Iterator[Task]:
        job_files = self.files if self.files is not None else default_files
        for target in self.paths:
            target = target.strip()
            if target:
                yield Task(self.machine, target, job_files, self.jump)

@dataclass(frozen=True)
class DeployConfig:
    files: List[FileInfo] = field(default_factory=list)
    jobs: List[TargetJob] = field(default_factory=list)

    def iter_tasks(self) -> Iterator[Task]:
        for job in self.jobs:
            yield from job.iter_tasks(self.files)

def default_config() -> DeployConfig:
    jump = JumpInfo("root", "111111", "11.241.197.7")

    ovs_rpm = FileInfo("/media/zxy/workspace/live", "openvswitch-g5-fpga-2.11.9.871-0.75bf9c3.dpdk_19.11.1.229.0.923cbf7.x86_64.rpm")
    ovs_dbg = FileInfo("/media/zxy/workspace/live", "ovs-bench openvswitch-g5-fpga-debuginfo-2.11.9.871-0.75bf9c3.dpdk_19.11.1.229.0.923cbf7.x86_64.rpm")
    dpdk_rpm = FileInfo("/media/zxy/workspace/livesmartnic-dpdk", "dpdk-g5-fpga-19.11.1.229-0.923cbf7.x86_64.rpm")
    dpdk_dbg = FileInfo("/media/zxy/workspace/livesmartnic-dpdk", "dpdk-g5-fpga-debuginfo-19.11.1.229-0.923cbf7.x86_64.rpm")
    yuncli = FileInfo("/media/zxy/workspace/live/yun_tool/bin", "yuncli")
    kingkong = FileInfo("/root/aover/rpmbuild/out_rpm", "kingkong_ctrl-5.1.0.40.osc_100g_multi_host.ovs.2.8.1.zbs.4.3.36-0.x86_64.rpm")

    return DeployConfig(
        files=[],
        jobs=[
            TargetJob(
                machine=MachineInfo("root", "111111", "6.24.137.202"),
                jump=jump,
                paths=["/export/jcloud-fpga/scripts/test"],
                files=[ovs_rpm, ovs_dbg, dpdk_rpm, dpdk_dbg, yuncli, kingkong],
            ),
            TargetJob(
                machine=MachineInfo("root", "111111", "192.168.11.169"),
                jump=None,
                paths=["/export/jcloud-fpga/scripts/test"],
                files=[yuncli],
            ),
        ],
    )

def truncate_middle(s: str, width: int) -> str:
    if len(s) <= width:
        return s
    keep = width - 3
    left = (keep + 1) // 2
    right = keep - left
    return s[:left] + "..." + s[-right:]

def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"

class LineSpinner:
    FRAMES = (".  ", ".. ", "...")

    def __init__(self, prefix: str, interval: float = 0.1):
        self.prefix = prefix
        self.interval = interval
        self._stop = threading.Event()
        self._start = time.monotonic()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        i = 0
        while not self._stop.is_set():
            frame = self.FRAMES[i % 3]
            i += 1
            elapsed = time.monotonic() - self._start
            sys.stdout.write(f"\r{self.prefix}{frame}  {elapsed:.1f}s\033[K")
            sys.stdout.flush()
            time.sleep(self.interval)

    def __enter__(self) -> "LineSpinner":
        self._thread.start()
        return self

    def __exit__(self, *_) -> None:
        self._stop.set()
        self._thread.join()

class SshCommandFactory:
    def __init__(self, jump: Optional[JumpInfo] = None):
        self.jump = jump

    def _proxy_option(self) -> List[str]:
        if not self.jump:
            return []
        proxy = (
            f"sshpass -p {shlex.quote(self.jump.password)} "
            f"ssh -W %h:%p -o StrictHostKeyChecking=no "
            f"{self.jump.ssh_target}"
        )
        return ["-o", f"ProxyCommand={proxy}"]

    def ssh(self, machine: MachineInfo, remote_cmd: str) -> List[str]:
        return [
            "sshpass", "-p", machine.password,
            "ssh", "-o", "StrictHostKeyChecking=no",
            *self._proxy_option(),
            machine.ssh_target, remote_cmd,
        ]

    def scp(self, machine: MachineInfo, local: str, remote: str) -> List[str]:
        return [
            "sshpass", "-p", machine.password,
            "scp", "-o", "StrictHostKeyChecking=no",
            *self._proxy_option(),
            local, f"{machine.ssh_target}:{remote}",
        ]

class TransferService:
    NAME_COL = 40
    SIZE_COL = 10

    def __init__(self, config: DeployConfig):
        self.config = config
        self.success = 0
        self.fail = 0
        self._details: List[Tuple[int, str]] = []
        self._start_time = 0.0

    @staticmethod
    def _run(cmd: List[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )

    @staticmethod
    def _clean_error(text: str) -> str:
        text = text.strip()
        if not text:
            return ""
        line = text.splitlines()[0]
        if line.startswith("scp: "):
            line = line[len("scp: "):]
        if ": " in line:
            line = line.rsplit(": ", 1)[-1]
        return line

    @staticmethod
    def _first_error(result: subprocess.CompletedProcess) -> str:
        text = (result.stderr or "").strip() or (result.stdout or "").strip()
        if not text:
            return f"exit {result.returncode}"
        return text.splitlines()[0]

    def _ensure_dir(self, factory: SshCommandFactory, machine: MachineInfo, target: str) -> bool:
        prefix = f"  {machine.host} 检查...  "
        with LineSpinner(prefix):
            remote = f"[ -d {shlex.quote(target)} ] || mkdir -p {shlex.quote(target)}"
            result = self._run(factory.ssh(machine, remote))

        sys.stdout.write("\r\033[K")
        sys.stdout.flush()

        if result.returncode != 0:
            print(f"  {Color.RED}✗ 目录创建失败: {target}{Color.NC}")
            print(f"    {Color.RED}{self._first_error(result)}{Color.NC}")
            return False
        return True

    def _send_file(self, factory: SshCommandFactory, machine: MachineInfo,
                   file: FileInfo, target: str, idx: int, total: int) -> bool:
        local = file.local_path
        exists = os.path.isfile(local)
        size_str = human_size(os.path.getsize(local)) if exists else "-"
        display_name = truncate_middle(file.file_name, self.NAME_COL)
        prefix = (
            f"  {idx}/{total}  "
            f"{display_name:<{self.NAME_COL}}  "
            f"{size_str:>{self.SIZE_COL}}  "
        )

        if not exists:
            sys.stdout.write(f"{prefix}{Color.RED}✗  本地不存在{Color.NC}\033[K\n")
            sys.stdout.flush()
            self.fail += 1
            self._details.append((idx, f"本地文件不存在: {local}"))
            return False

        start = time.monotonic()
        with LineSpinner(prefix):
            result = self._run(factory.scp(machine, local, target))
        elapsed = time.monotonic() - start

        if result.returncode == 0:
            sys.stdout.write(f"\r{prefix}{Color.GREEN}✓{Color.NC}  {elapsed:.2f}s\033[K\n")
            sys.stdout.flush()
            self.success += 1
            return True

        reason = self._clean_error(result.stderr) or self._clean_error(result.stdout) or f"exit {result.returncode}"
        sys.stdout.write(f"\r{prefix}{Color.RED}✗  {reason}{Color.NC}\033[K\n")
        sys.stdout.flush()
        self.fail += 1
        self._details.append((idx, reason))
        return False

    def _flush_details(self) -> None:
        self._details.clear()

    def run(self) -> int:
        self._start_time = time.monotonic()
        print()
        for task in self.config.iter_tasks():
            factory = SshCommandFactory(task.jump)
            print(f"{Color.GREEN}▶ {task.machine.host} : {task.target}{Color.NC}")
            print()

            if not self._ensure_dir(factory, task.machine, task.target):
                self._flush_details()
                print()
                continue

            total = len(task.files)
            for idx, file in enumerate(task.files, 1):
                self._send_file(factory, task.machine, file, task.target, idx, total)

            self._flush_details()
            print()

        self._summary()
        return self.fail

    def _summary(self) -> None:
        elapsed = time.monotonic() - self._start_time
        tasks = list(self.config.iter_tasks())
        host_count = len({t.machine.host for t in tasks})
        path_count = len(tasks)
        transfer_count = sum(len(t.files) for t in tasks)
        file_kinds = len({f.local_path for t in tasks for f in t.files})

        print(f"{Color.GREEN}▶ 汇总{Color.NC}")
        print(f"  任务    {host_count} 台机器 · {path_count} 个路径")
        print(f"  传输    {transfer_count} 次 · 涉及 {file_kinds} 个文件")
        print(
            f"  结果    {Color.GREEN}成功 {self.success}{Color.NC} · "
            f"{Color.RED}失败 {self.fail}{Color.NC}"
        )
        print(f"  时间    {elapsed:.2f}s")

def main() -> int:
    service = TransferService(default_config())
    return 1 if service.run() else 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n用户中断")
        sys.exit(130)