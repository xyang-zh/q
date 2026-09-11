#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import time
import shlex
import subprocess
import re
import argparse
from dataclasses import dataclass
from typing import Optional, List
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from colorama import init, Fore, Style
    init()
    N = Style.RESET_ALL
    R = Fore.RED
    G = Fore.GREEN
    Y = Fore.YELLOW
    B = Fore.BLUE
    C = Fore.CYAN
    BR = Fore.RED + Style.BRIGHT
    BG = Fore.GREEN + Style.BRIGHT
except ImportError:
    N = R = G = Y = B = C = BR = BG = ""

PASSWD = os.environ.get("IPMI_PASSWORD", "111111")
USER = "root"

SHUTDOWN_TIMEOUT = 800
NIC_DOWN_TIMEOUT = 60
NIC_UP_TIMEOUT = 240
RETRY_COUNT = 3
RETRY_DELAY = 1

@dataclass(frozen=True)
class JumpInfo:
    user: str
    password: str
    host: str

    @property
    def ssh_target(self) -> str:
        return f"{self.user}@{self.host}"

@dataclass(frozen=True)
class Machine:
    bmc: str
    dpu: str
    host: str
    desc: str
    jump: Optional[JumpInfo] = None

MACHINES = [
    Machine("6.24.136.202", "6.24.137.202", "6.24.137.222", "202"),
    Machine("6.24.136.216", "6.24.137.216", "6.24.137.248", "216"),
    Machine(
        "192.168.111.69", "192.168.11.169", "192.168.100.80", "169",
        jump=JumpInfo("root", "111111", "11.241.197.7"),
    ),
]

class Runner:
    def run(self, cmd: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
        raise NotImplementedError

class LocalRunner(Runner):
    def run(self, cmd: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )

class JumpRunner(Runner):
    def __init__(self, jump: JumpInfo):
        self.jump = jump

    def run(self, cmd: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
        remote_cmd = " ".join(shlex.quote(c) for c in cmd)
        ssh_cmd = [
            "sshpass", "-p", self.jump.password,
            "ssh", "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=5",
            self.jump.ssh_target,
            remote_cmd,
        ]
        return subprocess.run(
            ssh_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout + 15,
        )

def make_runner(machine: Machine) -> Runner:
    if machine.jump:
        return JumpRunner(machine.jump)
    return LocalRunner()

def fmt(t):
    h = t // 3600
    m = (t % 3600) // 60
    s = t % 60
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    parts.append(f"{s}s")
    return f"{C}{''.join(parts)}{N}"

def retry_cmd(runner: Runner, cmd: List[str], desc: str = "") -> bool:
    for i in range(1, RETRY_COUNT + 1):
        try:
            p = runner.run(cmd, timeout=30)
        except subprocess.TimeoutExpired:
            if i < RETRY_COUNT:
                time.sleep(RETRY_DELAY)
                continue
            print(f"\n{R}  {desc}超时{N}")
            return False
        if p.returncode == 0:
            return True
        if i < RETRY_COUNT:
            time.sleep(RETRY_DELAY)
    err = p.stderr.strip() or p.stdout.strip() or "未知错误"
    print(f"\n{R}  {desc}失败: {err}{N}")
    return False

def ping_host(runner: Runner, ip: str, count: int = 3, timeout: int = 1) -> bool:
    try:
        p = runner.run(
            ["ping", "-c", str(count), "-W", str(timeout), ip],
            timeout=count * (timeout + 1) + 15,
        )
        return p.returncode == 0
    except Exception:
        return False

def power_status(runner: Runner, bmc: str) -> Optional[str]:
    try:
        p = runner.run(
            ['ipmitool', '-H', bmc, '-I', 'lanplus', '-U', USER, '-P', PASSWD, 'power', 'status'],
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None
    return p.stdout.strip() if p.returncode == 0 else None

def restart_host(machine: Machine, shutdown_timeout: int = SHUTDOWN_TIMEOUT,
                 nic_down_timeout: int = NIC_DOWN_TIMEOUT,
                 nic_up_timeout: int = NIC_UP_TIMEOUT) -> bool:
    runner = make_runner(machine)
    bmc, dpu, host, desc = machine.bmc, machine.dpu, machine.host, machine.desc

    jump_hint = f"  jump:{C}{machine.jump.host}{N}" if machine.jump else ""
    start = time.time()
    print(f"{B}> {desc} 开始{N}  BMC:{bmc} DPU:{dpu} HOST:{host}{jump_hint}")
    print(" " * 80, end="")
    print("\r", end="", flush=True)

    def update_progress(step, elapsed, status=""):
        line = f"{Y}{step}{N} {fmt(elapsed)}"
        if status:
            line += f" {status}"
        print(f"\r{line}\033[K", end="", flush=True)

    update_progress("关机中...", 0)
    if not retry_cmd(runner,
                     ['ipmitool', '-H', bmc, '-I', 'lanplus', '-U', USER, '-P', PASSWD, 'power', 'off'],
                     "关机"):
        print(f"\n{R}  ✗ 关机失败{N}")
        return False

    elapsed = 0
    while elapsed < shutdown_timeout:
        st = power_status(runner, bmc)
        if st and re.search(r'off', st, re.I):
            update_progress("等待关机完成", elapsed, f"{G}✓{N}")
            time.sleep(0.5)
            break
        time.sleep(1)
        elapsed += 1
        update_progress("等待关机...", elapsed)
    else:
        print(f"\n{R}  ✗ 等待关机超时{N}")
        return False

    update_progress("关闭网卡...", elapsed)
    if not retry_cmd(runner,
                     ['ipmitool', '-H', bmc, '-I', 'lanplus', '-U', USER, '-P', PASSWD,
                      'raw', '0x30', '0xa4', '0x01', '0x00', '0x00'],
                     "关闭网卡"):
        print(f"\n{R}  ✗ 关闭网卡失败{N}")
        return False
    update_progress("网卡已关闭", elapsed, f"{G}✓{N}")
    time.sleep(0.5)

    elapsed = 0
    while elapsed < nic_down_timeout:
        if not ping_host(runner, dpu):
            update_progress("网卡已断电", elapsed, f"{G}✓{N}")
            time.sleep(0.5)
            break
        time.sleep(1)
        elapsed += 1
        update_progress("等待网卡断电...", elapsed)
    else:
        print(f"\n{R}  ✗ 等待网卡断电超时{N}")
        return False

    update_progress("上电中...", elapsed)
    if not retry_cmd(runner,
                     ['ipmitool', '-H', bmc, '-I', 'lanplus', '-U', USER, '-P', PASSWD, 'power', 'on'],
                     "上电"):
        print(f"\n{R}  ✗ 上电失败{N}")
        return False
    update_progress("已上电", elapsed, f"{G}✓{N}")
    time.sleep(0.5)

    elapsed = 0
    while elapsed < nic_up_timeout:
        if ping_host(runner, dpu):
            update_progress("网卡已恢复", elapsed, f"{G}✓{N}")
            time.sleep(0.5)
            break
        time.sleep(1)
        elapsed += 1
        update_progress("等待网卡启动...", elapsed)
    else:
        print(f"\n{R}  ✗ 等待网卡启动超时{N}")
        return False

    elapsed = 0
    while elapsed < nic_up_timeout:
        if ping_host(runner, host):
            update_progress("主机已启动", elapsed, f"{G}✓{N}")
            time.sleep(0.5)
            break
        time.sleep(1)
        elapsed += 1
        update_progress("等待主机启动...", elapsed)
    else:
        print(f"\n{R}  ✗ 等待主机启动超时{N}")
        return False

    print(f"\n{BG}✅ {desc} 完成")
    return True

def find_match(key: str) -> Machine:
    matches = [m for m in MACHINES if key in m.desc]
    if not matches:
        print(f"{BR}错误：未找到匹配 '{key}' 的机器{N}")
        sys.exit(1)
    if len(matches) > 1:
        print(f"{Y}警告：多个匹配：{N}")
        for i, m in enumerate(matches, 1):
            print(f"  [{i}] {m.desc} (BMC:{m.bmc})")
        print(f"{BR}错误：匹配不唯一{N}")
        sys.exit(1)
    return matches[0]

def parse_args():
    parser = argparse.ArgumentParser(description="IPMI 远程重启工具")
    parser.add_argument("target", nargs="?", help="机器描述关键字")
    parser.add_argument("-p", "--parallel", action="store_true", help="并行执行")
    parser.add_argument("-t", "--shutdown-timeout", type=int, help="覆盖关机等待超时（秒）")
    return parser.parse_args()

def main():
    args = parse_args()
    targets = [find_match(args.target)] if args.target else MACHINES
    timeout = args.shutdown_timeout if args.shutdown_timeout else SHUTDOWN_TIMEOUT

    success = failed = 0
    start_all = time.time()

    if args.parallel:
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {executor.submit(restart_host, m, timeout): m for m in targets}
            for future in as_completed(futures):
                m = futures[future]
                try:
                    if future.result():
                        success += 1
                    else:
                        failed += 1
                except Exception as e:
                    print(f"{BR}异常 [{m.desc}]: {e}{N}")
                    failed += 1
    else:
        for m in targets:
            if restart_host(m, timeout):
                success += 1
            else:
                failed += 1

    print(f"\n开始: {C}{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(start_all))}{N}")
    print(f"结束: {C}{time.strftime('%Y-%m-%d %H:%M:%S')}{N}")
    print(f"总时间 {fmt(int(time.time() - start_all))}")
    print(f"成功: {G}{success}{N} 台 . 失败: {R}{failed}{N} 台")
    sys.exit(failed)

if __name__ == "__main__":
    main()
