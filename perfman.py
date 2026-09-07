#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
网络性能测试工具集

支持四种测试类型：
  - ping    : 连通性测试（默认 ns_end=20，可通过 -n 调整）
  - wrk     : HTTP 压力测试（默认 ns_end=8）
  - netperf : 网络性能测试（默认 ns_end=2）
  - iperf3  : 带宽测试（默认 ns_end=20）

使用示例:
  perfman.py -t ping -n 100                     # ping 测试，ns2~ns100
  perfman.py -t wrk -m cc ll -r 2               # wrk 测试，2轮
  perfman.py -t iperf3 -m tcp udp -n 20         # iperf3 测试
  perfman.py -t ping --parallel 4               # 4 个命名空间并行测试
  perfman.py -l                                 # 列出所有模式
  perfman.py -t iperf3 -l                       # 列出 iperf3 模式
  perfman.py -t ping --json                     # 以 JSON 输出结果
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import signal
import subprocess
import sys
import shutil
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from typing import Iterator, Optional, Sequence, Dict, List

Fore = None
Style = None
console = None
psutil = None
_HAS_PSUTIL = False


class Console:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if hasattr(self, "_initialized"):
            return

        self._initialized = True
        self._enabled = False
        self._fore = None
        self._style = None

        try:
            import colorama
            from colorama import Fore, Style

            colorama.init(autoreset=False)

            self._enabled = True
            self._fore = Fore
            self._style = Style

        except ImportError:

            class _Dummy:
                def __getattr__(self, _name: str) -> str:
                    return ""

            self._fore = _Dummy()
            self._style = _Dummy()

    def cprint(self, color: str, text: str) -> None:
        if self._enabled:
            print(f"{color}{text}{self._style.RESET_ALL}")
        else:
            print(text)

    @property
    def fore(self):
        return self._fore

    @property
    def style(self):
        return self._style


def _init_console() -> None:
    global console, Fore, Style
    if console is None:
        console = Console()

    Fore = console.fore
    Style = console.style


def _init_psutil() -> None:
    global psutil, _HAS_PSUTIL

    try:
        import psutil

        _HAS_PSUTIL = True
    except ImportError:
        psutil = None
        _HAS_PSUTIL = False


def _ensure_deps() -> None:
    _init_console()
    _init_psutil()


NETNS_RUN_DIR = "/var/run/netns"


@dataclasses.dataclass
class NsRange:
    start: int
    end: int
    step: int = 2

    def __iter__(self) -> Iterator[int]:
        return iter(range(self.start, self.end + 1, self.step))

    @property
    def count(self) -> int:
        return len(range(self.start, self.end + 1, self.step))


@dataclasses.dataclass
class TestConfig:
    duration: int = 10
    client_range: NsRange = dataclasses.field(default_factory=lambda: NsRange(2, 2, 2))
    cpu: str = "1-31"
    server_cpu: str = "224-255"
    ns_end: int = 0
    ns_start: int = 2
    rounds: int = 1
    parallel: int = 1          # 最大并行数，默认 1

    @property
    def server_range(self) -> NsRange:
        cr = self.client_range
        return NsRange(cr.start + 1, cr.end + 1, cr.step)


class TestError(Exception):
    pass


class EnvError(TestError):
    pass


def cprint(color: str, text: str) -> None:
    if console is not None:
        console.cprint(color, text)
    else:
        print(text)


def ns_path(ns: str) -> str:
    return os.path.join(NETNS_RUN_DIR, ns)


def ns_exists(ns: str) -> bool:
    return os.path.exists(ns_path(ns))


def _parse_ns_num(ns: str) -> int:
    if ns.startswith("ns") and ns[2:].isdigit():
        return int(ns[2:])
    raise ValueError(f"无效的命名空间格式: {ns}")


def run_cmd(
    cmd: Sequence[str] | str,
    *,
    timeout: Optional[float] = None,
    check: bool = False,
    capture: bool = False,
    shell: bool = False,
    show: bool = False,
) -> Optional[str]:
    if capture:
        stdout = subprocess.PIPE
    elif show:
        stdout = None
    else:
        stdout = subprocess.DEVNULL

    stderr = None if show else subprocess.DEVNULL

    try:
        result = subprocess.run(
            cmd,
            timeout=timeout,
            check=check,
            shell=shell,
            stdout=stdout,
            stderr=stderr,
            text=True,
        )
        return result.stdout.strip() if capture else None
    except subprocess.TimeoutExpired:
        cprint(Fore.RED, "警告: 命令超时")
        return None
    except subprocess.CalledProcessError:
        return None


def bg_run(cmd: str) -> subprocess.Popen:
    return subprocess.Popen(
        cmd,
        shell=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def ns_exec(ns: str, *args: str) -> list[str]:
    return ["ip", "netns", "exec", ns, *args]


def _filter_pids_by_name(
    pids: list[int],
    target_name: str,
    ns: Optional[str] = None,
    exclude: int = 0,
) -> list[int]:
    base = os.path.basename(target_name)
    result = []

    def _exec_in_env(cmd_args):
        if ns:
            return run_cmd(ns_exec(ns, *cmd_args), capture=True, timeout=2)
        return run_cmd(cmd_args, capture=True, timeout=2)

    for pid in pids:
        if pid == exclude:
            continue

        comm_out = _exec_in_env(["cat", f"/proc/{pid}/comm"])
        if comm_out and comm_out == base:
            result.append(pid)
            continue

        ps_out = _exec_in_env(["ps", "-p", str(pid), "-o", "comm="])
        if ps_out and ps_out == base:
            result.append(pid)
            continue

        if ns is None:
            args_out = run_cmd(["ps", "-p", str(pid), "-o", "args="], capture=True)
            if args_out and args_out.split()[0] in (target_name, base):
                result.append(pid)
                continue

    return result


def kill_procs(name: str, exclude: int = 0) -> None:
    base = os.path.basename(name)

    if _HAS_PSUTIL:
        for proc in psutil.process_iter(["pid", "cmdline"]):
            if proc.info["pid"] == exclude:
                continue

            cmdline = proc.info.get("cmdline")
            if not cmdline:
                continue

            exe = cmdline[0]
            if exe == name or os.path.basename(exe) == base:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.5)
                except (psutil.NoSuchProcess, psutil.TimeoutExpired):
                    try:
                        proc.kill()
                    except psutil.NoSuchProcess:
                        pass
        return

    output = run_cmd(["pgrep", "-f", name], capture=True)
    if not output:
        return

    candidates = [int(p) for p in output.split()]
    target_pids = _filter_pids_by_name(candidates, name, ns=None, exclude=exclude)

    if not target_pids:
        return

    for pid in target_pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    time.sleep(0.5)
    for pid in target_pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def kill_in_ns(ns: str, pattern: str) -> None:
    my_pid = os.getpid()
    out = run_cmd(ns_exec(ns, "pgrep", "-f", pattern), capture=True, timeout=5)
    if not out:
        return

    candidates = [int(p) for p in out.split()]
    target_pids = _filter_pids_by_name(candidates, pattern, ns=ns, exclude=my_pid)

    if not target_pids:
        return
    run_cmd(ns_exec(ns, "kill", *map(str, target_pids)), timeout=5)


def clean_servers(pattern: str, ns_range: NsRange) -> None:
    for i in ns_range:
        kill_in_ns(f"ns{i}", pattern)
    time.sleep(0.1)


def check_env(
    client_range: NsRange,
    server_range: NsRange,
    client_bin: Optional[str] = None,
    server_bin: Optional[str] = None,
) -> None:
    errors = []

    for i in client_range:
        ns = f"ns{i}"
        if not ns_exists(ns):
            errors.append(f"客户端命名空间 {ns} 不存在")

    for i in server_range:
        ns = f"ns{i}"
        if not ns_exists(ns):
            errors.append(f"服务端命名空间 {ns} 不存在")

    if client_bin and not _is_executable(client_bin):
        errors.append(f"客户端程序 {client_bin} 不可执行")

    if server_bin and not _is_executable(server_bin):
        errors.append(f"服务端程序 {server_bin} 不可执行")

    if errors:
        for e in errors:
            cprint(Fore.RED, f"错误: {e}")
        raise EnvError("环境检查失败")


def _is_executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def check_reachable(ns: str, ip: str, port: Optional[int] = None) -> None:
    if port:
        cmd = ns_exec(ns, "nc", "-z", "-w", "1", ip, str(port))
    else:
        cmd = ns_exec(ns, "ping", "-c", "1", "-W", "1", ip)

    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError:
        target = f"{ip}:{port}" if port else f"{ip}(ping)"
        raise TestError(f"{ns} 无法连接服务端 {target}")


def wait_port(ns: str, port: int, timeout: float = 4.0) -> bool:
    deadline = time.time() + timeout

    while time.time() < deadline:
        out = run_cmd(ns_exec(ns, "ss", "-tuln"), capture=True)
        if out and f":{port}" in out:
            return True

        time.sleep(0.5)

    return False


def wait_proc(ns: str, pattern: str, timeout: float = 2.0) -> bool:
    base = os.path.basename(pattern)
    deadline = time.time() + timeout

    while time.time() < deadline:
        out = run_cmd(ns_exec(ns, "pgrep", "-f", pattern), capture=True, timeout=2)
        if out:
            for pid_str in out.split():
                pid = int(pid_str)
                comm_out = run_cmd(
                    ns_exec(ns, "cat", f"/proc/{pid}/comm"), capture=True, timeout=1
                )
                if comm_out and comm_out == base:
                    return True

                ps_out = run_cmd(
                    ns_exec(ns, "ps", "-p", pid_str, "-o", "comm="),
                    capture=True,
                    timeout=1,
                )
                if ps_out and ps_out == base:
                    return True

        time.sleep(0.1)

    return False


@lru_cache(maxsize=None)
def calc_ip(base: int) -> str:
    """根据命名空间编号计算对应的 IP 地址。
    规则：
    - base < 256:  third=228 + (base-1)//255, fourth=(base-1)%255+1
    - base >= 256: third=229 + (base-1)//255, fourth=(base-1)%255
    """
    if base < 256:
        third = 228 + (base - 1) // 255
        fourth = (base - 1) % 255 + 1
    else:
        third = 229 + (base - 1) // 255
        fourth = (base - 1) % 255
    return f"192.168.{third}.{fourth}"


class Perfman:
    """测试基类（注册到这里）"""

    GRACE_PERIOD: float = 3.0
    TIMEOUT_MULTIPLIER: float = 6.0
    TEST_TYPE: str = ""
    MODES: list[str] = []

    _registry: dict[str, type[Perfman]] = {}

    def __init__(self, cfg: TestConfig, modes: Optional[list[str]] = None) -> None:
        self.cfg = cfg
        self._modes = modes or self.supported_modes()
        self._interrupted = False
        self._records: list[dict] = []
        self._child_pids: List[int] = []
        self._server_pids: Dict[str, List[int]] = {}
        self._active_tasks: Dict[int, subprocess.Popen] = {}
        self._lock = threading.Lock()
        self._records_lock = threading.Lock()

        end = self.cfg.ns_end if self.cfg.ns_end > 0 else self.default_ns_end()
        start = self.cfg.ns_start if self.cfg.ns_start > 0 else 2
        self.cfg.client_range = NsRange(start, end, 2)
        self._srv_range = self.cfg.server_range

    @classmethod
    def register(cls, subclass: type[Perfman]) -> type[Perfman]:
        key = subclass.TEST_TYPE
        if not key:
            raise RuntimeError(f"{subclass.__name__} 未定义 TEST_TYPE")

        if key in cls._registry:
            raise RuntimeError(f"测试类型 '{key}' 重复注册")

        cls._registry[key] = subclass
        return subclass

    @classmethod
    def types(cls) -> list[str]:
        return list(cls._registry.keys())

    @classmethod
    def get(cls, test_type: str) -> Optional[type[Perfman]]:
        return cls._registry.get(test_type)

    @classmethod
    def create(
        cls, test_type: str, modes: list[str], ns_end: int, ns_start: int,
        rounds: int, parallel: int
    ) -> Perfman:
        subclass = cls._registry.get(test_type)
        if subclass is None:
            raise TestError(f"未知测试类型: {test_type}")

        supported = subclass.supported_modes()
        if not supported and modes:
            cprint(Fore.YELLOW, f"警告: 测试类型 '{test_type}' 不支持任何模式，已忽略 '-m' 参数")
            modes = []

        if modes and "all" in modes:
            modes = list(supported)

        cfg = TestConfig(
            ns_end=ns_end,
            ns_start=ns_start,
            rounds=rounds,
            parallel=parallel
        )
        return subclass(cfg, modes)

    @classmethod
    def list_modes(cls, test_type: Optional[str] = None) -> None:
        if test_type is None:
            print(f"{Fore.GREEN}所有测试类型支持的模式:{Style.RESET_ALL}")
            for t, sub in cls._registry.items():
                ms = sub.supported_modes()
                if ms:
                    print(f"  {t}: {', '.join(ms)}")
                else:
                    print(f"  {t}: 无模式（固定测试）")
            return

        sub = cls._registry.get(test_type)
        if sub is None:
            cprint(Fore.RED, f"未知测试类型: {test_type}")
            return

        ms = sub.supported_modes()
        if ms:
            print(
                f"{Fore.GREEN}{test_type} 支持的模式: {', '.join(ms)}{Style.RESET_ALL}"
            )
        else:
            print(f"{Fore.GREEN}{test_type} 无模式（固定测试）{Style.RESET_ALL}")

    @classmethod
    def supported_modes(cls) -> list[str]:
        return list(cls.MODES)

    def ctrl_cleanup(self) -> None:
        """紧急清理：杀死本实例记录的所有子进程。"""
        with self._lock:
            for pid in self._child_pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self._child_pids.clear()
            self._server_pids.clear()
            self._active_tasks.clear()

    @classmethod
    def has_server_cls(cls) -> bool:
        return True

    def install_signal_handler(self) -> None:
        signal.signal(signal.SIGINT, self._on_sigint)

    def _on_sigint(self, signum: int, frame) -> None:
        self._interrupted = True

        with self._lock:
            # 遍历所有活跃任务，先发 SIGINT
            for proc in list(self._active_tasks.values()):
                if proc.poll() is None:
                    self._kill_group(proc, signal.SIGINT)

            grace = self.grace_period()
            waited = 0.0

            # 等待子进程退出
            while waited < grace:
                all_exited = True
                for proc in list(self._active_tasks.values()):
                    if proc.poll() is None:
                        all_exited = False
                        break
                if all_exited:
                    break
                time.sleep(0.05)
                waited += 0.05

            # 超时则强杀
            for proc in list(self._active_tasks.values()):
                if proc.poll() is None:
                    self._kill_group(proc, signal.SIGKILL)

        raise KeyboardInterrupt

    def grace_period(self) -> float:
        return self.GRACE_PERIOD

    # ---- 子类必须实现 ----
    def default_ns_end(self) -> int:
        raise NotImplementedError

    @classmethod
    def server_ident_cls(cls) -> str:
        raise NotImplementedError

    def start_server(self, srv_ns: str, srv_ip: str) -> bool:
        raise NotImplementedError

    def build_cmd(self, ns: str, srv_ip: str, mode: str) -> str:
        raise NotImplementedError

    def summary_extra(self) -> list[str]:
        raise NotImplementedError

    # ---- 可选钩子 ----
    @classmethod
    def client_ident_cls(cls) -> str:
        return ""

    def has_server(self) -> bool:
        return True

    def pre_run_hook(self, ns: str, srv_ns: str, srv_ip: str, mode: str) -> None:
        pass

    def env_bins(self) -> tuple[Optional[str], Optional[str]]:
        return (None, None)

    def check_extra_env(self) -> None:
        pass

    def stop_server(self, srv_ns: str) -> None:
        pids = self._server_pids.get(srv_ns, [])
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        self._server_pids.pop(srv_ns, None)

    def clean_servers(self) -> None:
        """定向清理本实例的服务端进程。"""
        with self._lock:
            for ns, pids in list(self._server_pids.items()):
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            self._server_pids.clear()

    def connectivity_port(self) -> Optional[int]:
        return None

    def run_test(self, ns: str, srv_ns: str, srv_ip: str, mode: str) -> None:
        cmd = self.build_cmd(ns, srv_ip, mode)
        self.pre_run_hook(ns, srv_ns, srv_ip, mode)
        status = self.run_test_command(cmd, ns, timeout=self.cmd_timeout())
        with self._records_lock:
            self._records.append(
                {
                    "client_ns": ns,
                    "server_ns": srv_ns,
                    "server_ip": srv_ip,
                    "mode": mode,
                    "status": "completed" if status else "timeout",
                }
            )

    def cmd_timeout(self) -> Optional[int]:
        return int(self.cfg.duration * self.TIMEOUT_MULTIPLIER)

    def test_name(self) -> str:
        return self.TEST_TYPE

    def modes_label(self) -> Optional[list[str]]:
        return self._modes if self._modes else None

    def on_run_start(self) -> None:
        pass

    def run_single(self, i: int) -> None:
        """单个 ns 对的测试逻辑（在线程中执行）。"""
        ns = f"ns{i}"
        srv_ns = f"ns{i + 1}"
        srv_ip = calc_ip(i + 1)

        try:
            if self.has_server():
                if not self.start_server(srv_ns, srv_ip):
                    self.clean_servers()
                    raise TestError(f"无法启动服务端: {srv_ns}")
                check_reachable(ns, srv_ip, self.connectivity_port())

            for mode in self.modes_label() or [None]:
                if self._interrupted:
                    break
                self.run_test(ns, srv_ns, srv_ip, mode)

            if self.has_server():
                self.stop_server(srv_ns)

        except TestError as e:
            print(f"{Fore.RED}[{ns}] 测试失败: {e}{Style.RESET_ALL}")
            with self._records_lock:
                self._records.append(
                    {
                        "client_ns": ns,
                        "server_ns": srv_ns,
                        "server_ip": srv_ip,
                        "mode": None,
                        "status": "failed",
                        "error": str(e),
                    }
                )
        except Exception as e:
            print(f"{Fore.RED}[{ns}] 异常: {e}{Style.RESET_ALL}")
            with self._records_lock:
                self._records.append(
                    {
                        "client_ns": ns,
                        "server_ns": srv_ns,
                        "server_ip": srv_ip,
                        "mode": None,
                        "status": "failed",
                        "error": str(e),
                    }
                )

    def run(self) -> None:
        client_bin, server_bin = self.env_bins()
        check_env(self.cfg.client_range, self._srv_range, client_bin, server_bin)
        self.check_extra_env()

        self.clean_servers()
        self._print_header()
        self.on_run_start()

        self._clean_log_dir()

        start = time.time()
        try:
            tasks = []
            for round_idx in range(1, self.cfg.rounds + 1):
                if self._interrupted:
                    break
                if self.cfg.rounds > 1:
                    print(f"第 {round_idx}/{self.cfg.rounds} 轮")
                for i in self.cfg.client_range:
                    if self._interrupted:
                        break
                    tasks.append((round_idx, i))

            if not tasks:
                return

            parallel = self.cfg.parallel

            if parallel <= 1:
                # 串行执行
                for round_idx, i in tasks:
                    if self._interrupted:
                        break
                    self.run_single(i)
            else:
                # ---------- 并行执行：流式提交 ----------
                task_iter = iter(tasks)
                with ThreadPoolExecutor(max_workers=parallel) as executor:
                    futures = {}  # future -> (round_idx, i)

                    # 初始填充 parallel 个任务
                    for _ in range(parallel):
                        try:
                            round_idx, i = next(task_iter)
                        except StopIteration:
                            break
                        future = executor.submit(self.run_single, i)
                        futures[future] = (round_idx, i)

                    # 循环处理完成的任务
                    while futures:
                        # 等待任意一个任务完成（或中断）
                        try:
                            for future in as_completed(list(futures.keys())):
                                round_idx, i = futures.pop(future)
                                try:
                                    future.result(timeout=0)
                                except TestError as e:
                                    print(f"{Fore.RED}[ns{i}] 测试失败: {e}{Style.RESET_ALL}")
                                except Exception as e:
                                    print(f"{Fore.RED}[ns{i}] 异常: {e}{Style.RESET_ALL}")

                                if not self._interrupted:
                                    try:
                                        new_round, new_i = next(task_iter)
                                        new_future = executor.submit(self.run_single, new_i)
                                        futures[new_future] = (new_round, new_i)
                                    except StopIteration:
                                        pass
                                break
                        except KeyboardInterrupt:
                            self._interrupted = True
                            for f in list(futures.keys()):
                                f.cancel()
                            self.clean_servers()
                            break
        finally:
            self.clean_servers()

        if not self._interrupted:
            self._show_summary(start)

    def _kill_group(self, proc: subprocess.Popen, sig: int = signal.SIGKILL) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError):
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                pass

    def _exec_with_interrupt(self, cmd: Sequence[str], ns: str, timeout: float = 5.0) -> Optional[int]:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        with self._lock:
            self._child_pids.append(proc.pid)
            self._active_tasks[proc.pid] = proc

        try:
            deadline = time.time() + timeout
            while time.time() < deadline:
                if self._interrupted:
                    self._kill_group(proc, signal.SIGKILL)
                    return None
                try:
                    proc.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if proc.poll() is None:
                self._kill_group(proc, signal.SIGKILL)
                return None
            return proc.returncode
        except KeyboardInterrupt:
            self._kill_group(proc, signal.SIGKILL)
            raise
        finally:
            with self._lock:
                self._active_tasks.pop(proc.pid, None)

    def _print_header(self) -> None:
        cr = self.cfg.client_range
        parts = [
            f"{Fore.YELLOW}范围: {Fore.GREEN}ns{cr.start} ~ ns{cr.end}"
            f"（间隔{cr.step}）{Style.RESET_ALL}",
            f"{Fore.YELLOW}数量: {Fore.GREEN}{cr.count}{Style.RESET_ALL}",
            f"{Fore.YELLOW}时长: {Fore.GREEN}{self.cfg.duration} 秒/轮{Style.RESET_ALL}",
            f"{Fore.YELLOW}轮数: {Fore.GREEN}{self.cfg.rounds}{Style.RESET_ALL}",
            f"{Fore.YELLOW}并行: {Fore.GREEN}{self.cfg.parallel}{Style.RESET_ALL}",
        ]
        if self.cfg.parallel > 1:
            parts.append(
                f"{Fore.YELLOW}日志: {Fore.GREEN}./perfman-log/ns*{self.TEST_TYPE}.txt{Style.RESET_ALL}"
            )
        modes = self.modes_label()
        if modes:
            parts.append(
                f"{Fore.YELLOW}模式: {Fore.GREEN}{', '.join(modes)}{Style.RESET_ALL}"
            )
        print("\n".join(parts))
        print()

    def _show_summary(self, start: float) -> None:
        elapsed = time.time() - start
        extra = self.summary_extra()
        extra.append(f"时间: {int(elapsed // 60)} 分 {int(elapsed % 60)} 秒")

        total = self.cfg.client_range.count * self.cfg.rounds
        success = sum(1 for r in self._records if r.get("status") == "completed")
        failed = sum(1 for r in self._records if r.get("status") in ("failed", "timeout"))

        print()
        cprint(Fore.GREEN, f"计划次数: {total}")
        cprint(Fore.GREEN, f"成功: {success}")
        if failed > 0:
            cprint(Fore.RED, f"失败: {failed}")
        else:
            cprint(Fore.GREEN, f"失败: {failed}")
        unfinished = total - success - failed
        if unfinished > 0:
            cprint(Fore.YELLOW, f"未完成: {unfinished}")

        for line in extra:
            cprint(Fore.GREEN, line)

    def run_test_command(self, cmd: str, ns: str, timeout: Optional[int] = None) -> bool:
        """执行测试命令，并行时输出到日志文件，串行时直接打印。"""
        if self.cfg.parallel > 1:
            print(f"({ns}) >  {cmd}")
        else:
            print(f"\n({ns}) >  {cmd}\n")
        sys.stdout.flush()

        if self.cfg.parallel > 1:
            log_dir = "./perfman-log"
            os.makedirs(log_dir, exist_ok=True)
            log_file = os.path.join(log_dir, f"{ns}-{self.TEST_TYPE}.txt")
            with open(log_file, 'a') as f:
                proc = subprocess.Popen(
                    cmd,
                    shell=True,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    text=True,
                )
        else:
            proc = subprocess.Popen(
                cmd,
                shell=True,
                stdout=None,
                stderr=None,
                start_new_session=True,
            )

        with self._lock:
            self._child_pids.append(proc.pid)
            self._active_tasks[proc.pid] = proc

        try:
            proc.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            self._kill_group(proc, signal.SIGINT)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._kill_group(proc, signal.SIGKILL)
            print(f"{Fore.RED}[{ns}] 警告: 命令超时{Style.RESET_ALL}")
            return False
        finally:
            with self._lock:
                self._active_tasks.pop(proc.pid, None)

    def to_json(self) -> str:
        return json.dumps(
            {
                "test_type": self.TEST_TYPE,
                "modes": self._modes,
                "client_range": {
                    "start": self.cfg.client_range.start,
                    "end": self.cfg.client_range.end,
                    "step": self.cfg.client_range.step,
                },
                "rounds": self.cfg.rounds,
                "parallel": self.cfg.parallel,
                "results": self._records,
            },
            ensure_ascii=False,
            indent=2,
        )

    def _clean_log_dir(self) -> None:
        """清理日志目录下的所有文件，保留目录本身。"""
        log_dir = "./perfman-log"
        if os.path.exists(log_dir):
            shutil.rmtree(log_dir)
        os.makedirs(log_dir, exist_ok=True)


@Perfman.register
class Ping(Perfman):
    TEST_TYPE = "ping"
    MODES = []
    GRACE_PERIOD = 0.5

    def default_ns_end(self) -> int:
        return 20

    @classmethod
    def has_server_cls(cls) -> bool:
        return False

    @classmethod
    def server_ident_cls(cls) -> str:
        return ""

    def has_server(self) -> bool:
        return False

    def clean_servers(self) -> None:
        pass

    def summary_extra(self) -> list[str]:
        return []

    def on_run_start(self) -> None:
        self._total = 0
        self._passed = 0
        self._failed = 0

    def run_test(self, ns: str, srv_ns: str, srv_ip: str, mode: str) -> None:
        self._total += 1
        src_eth = f"eth{_parse_ns_num(ns)}"
        dst_eth = f"eth{_parse_ns_num(srv_ns)}"
        ok, msg = self._check_one(ns, src_eth, srv_ns, dst_eth, srv_ip)

        if ok:
            print(f"[{ns}] {Fore.GREEN}通（{srv_ip}）{Style.RESET_ALL}")
            self._passed += 1
        else:
            print(f"[{ns}] {Fore.RED}{msg}{Style.RESET_ALL}")
            self._failed += 1
        with self._records_lock:
            self._records.append(
                {
                    "src_ns": ns,
                    "dst_ns": srv_ns,
                    "ip": srv_ip,
                    "passed": ok,
                    "message": msg,
                    "status": "completed" if ok else "failed",
                }
            )

    def _show_summary(self, start: float) -> None:
        print()
        cprint(Fore.YELLOW, f"总数:  {self._total}")
        if self._total > 0:
            cprint(
                Fore.GREEN,
                f"通过:  {self._passed}（{self._passed * 100 / self._total:.2f}%）",
            )
            cprint(
                Fore.RED,
                f"失败:  {self._failed}（{self._failed * 100 / self._total:.2f}%）",
            )

    def _check_one(
        self, src_ns: str, src_eth: str, dst_ns: str, dst_eth: str, ip: str
    ) -> tuple[bool, str]:
        if not ns_exists(src_ns):
            return False, f"{src_ns} 不存在"

        if not self._link_exists(src_ns, src_eth):
            return False, f"{src_ns} 没有 {src_eth}"

        if not ns_exists(dst_ns):
            return False, f"没有 {dst_ns}"

        if not self._link_exists(dst_ns, dst_eth):
            return False, f"{dst_ns} 没有 {dst_eth}"

        if self._interrupted:
            return False, "用户中断"

        rc = self._exec_with_interrupt(
            ns_exec(src_ns, "ping", ip, "-i", "0.01", "-c", "3", "-W", "1", "-q"),
            src_ns,
            timeout=5,
        )

        if rc is None:
            return False, "用户中断" if self._interrupted else "超时"

        return (True, "") if rc == 0 else (False, f"不通（{ip}）")

    def _link_exists(self, ns: str, eth: str) -> bool:
        if self._interrupted:
            return False

        rc = self._exec_with_interrupt(
            ns_exec(ns, "ip", "link", "show", eth), ns, timeout=3
        )
        return rc == 0


@Perfman.register
class Wrk(Perfman):
    TEST_TYPE = "wrk"
    # cc 短连接，ll 长连接
    MODES = ["cc", "ll"]
    GRACE_PERIOD = 3.0
    TIMEOUT_MULTIPLIER = 6.0
    DURATION = 10
    THREAD = 20
    CONN = 1024
    PORT = 80
    CPU = "192-223"
    CLIENT_BIN = "./wrk/wrk"
    SERVER_BIN = "/usr/local/nginx/sbin/nginx"
    CONF_PREFIX = "/usr/local/nginx/conf/eth"
    CONF_SUFFIX = ".conf"

    def __init__(self, cfg: TestConfig, modes: Optional[list[str]] = None) -> None:
        super().__init__(cfg, modes)
        self.cfg.duration = self.DURATION
        self.cfg.cpu = self.CPU

    def default_ns_end(self) -> int:
        return 8

    @classmethod
    def client_ident_cls(cls) -> str:
        return cls.CLIENT_BIN

    @classmethod
    def server_ident_cls(cls) -> str:
        return cls.SERVER_BIN

    def env_bins(self) -> tuple[Optional[str], Optional[str]]:
        return (self.CLIENT_BIN, self.SERVER_BIN)

    def connectivity_port(self) -> Optional[int]:
        return self.PORT

    def check_extra_env(self) -> None:
        for i in self._srv_range:
            conf = self._conf_path(i)
            if not os.path.isfile(conf):
                raise TestError(f"nginx配置文件没有 - {conf}")

    def start_server(self, srv_ns: str, srv_ip: str) -> bool:
        conf = self._conf_path(_parse_ns_num(srv_ns))
        return self._start_nginx(srv_ns, self.SERVER_BIN, conf)

    def build_cmd(self, ns: str, srv_ip: str, mode: str) -> str:
        cmd = (
            f"taskset -c {self.CPU} ip netns exec {ns} {self.CLIENT_BIN} "
            f"--connections={self.CONN} --duration={self.DURATION}s "
            f"--threads={self.THREAD} --latency "
            f"http://{srv_ip}:{self.PORT}/index.html"
        )
        return f"{cmd} -H 'Connection: Close'" if mode == "cc" else cmd

    def pre_run_hook(self, ns: str, srv_ns: str, srv_ip: str, mode: str) -> None:
        conf = self._conf_path(_parse_ns_num(srv_ns))
        postpone = 0 if mode == "cc" else 10000
        self._modify_conf(conf, postpone)
        self._reload_nginx(srv_ns, self.SERVER_BIN, conf)

    def summary_extra(self) -> list[str]:
        return [
            f"配置: {self.THREAD} 线程 / {self.CONN} 连接 / {self.DURATION}秒",
            f"类型: {', '.join(self._modes)}",
        ]

    def _conf_path(self, ns_num: int) -> str:
        return f"{self.CONF_PREFIX}{ns_num}{self.CONF_SUFFIX}"

    def _start_nginx(self, ns: str, server_bin: str, conf: str) -> bool:
        kill_in_ns(ns, server_bin)

        time.sleep(0.1)

        proc = subprocess.Popen(
            ns_exec(ns, server_bin, "-c", conf),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with self._lock:
            self._child_pids.append(proc.pid)
            self._server_pids.setdefault(ns, []).append(proc.pid)

        time.sleep(0.2)

        return wait_proc(ns, server_bin)

    def _reload_nginx(self, ns: str, server_bin: str, conf: str) -> None:
        run_cmd(ns_exec(ns, server_bin, "-c", conf, "-s", "reload"))

    def _modify_conf(self, conf: str, value: int) -> None:
        with open(conf, "r", encoding="utf-8") as f:
            lines = f.readlines()

        with open(conf, "w", encoding="utf-8") as f:
            for line in lines:
                if line.strip().startswith("postpone_output"):
                    f.write(f"postpone_output {value};\n")
                else:
                    f.write(line)


@Perfman.register
class Netperf(Perfman):
    TEST_TYPE = "netperf"
    MODES = ["TCP_CC", "TCP_STREAM", "UDP_STREAM", "TCP_RR", "UDP_RR"]
    GRACE_PERIOD = 3.0
    TIMEOUT_MULTIPLIER = 10.0
    PORT = 12865
    CLIENT_BIN = "./netperf"
    SERVER_BIN = "/usr/bin/netserver"

    def __init__(self, cfg: TestConfig, modes: Optional[list[str]] = None) -> None:
        super().__init__(cfg, modes)
        self.cfg.duration = 10

    def default_ns_end(self) -> int:
        return 2

    @classmethod
    def client_ident_cls(cls) -> str:
        return cls.CLIENT_BIN

    @classmethod
    def server_ident_cls(cls) -> str:
        return cls.SERVER_BIN

    def env_bins(self) -> tuple[Optional[str], Optional[str]]:
        return (self.CLIENT_BIN, self.SERVER_BIN)

    def connectivity_port(self) -> Optional[int]:
        return self.PORT

    def start_server(self, srv_ns: str, srv_ip: str) -> bool:
        return self._start_netserver(srv_ns, self.cfg.server_cpu, self.SERVER_BIN, self.PORT)

    def build_cmd(self, ns: str, srv_ip: str, mode: str) -> str:
        return (
            f"taskset -c {self.cfg.cpu} ip netns exec {ns} "
            f"{self.CLIENT_BIN} -t {mode} -l {self.cfg.duration} "
            f"-H {srv_ip} -p {self.PORT}"
        )

    def summary_extra(self) -> list[str]:
        return [
            f"配置: {self.cfg.duration}秒",
            f"类型: {', '.join(self._modes)}",
        ]

    def _start_netserver(self, ns: str, server_cpu: str, server_bin: str, port: int) -> bool:
        kill_in_ns(ns, server_bin)

        time.sleep(0.1)
        cmd = f"taskset -c {server_cpu} ip netns exec {ns} {server_bin} -p {port}"
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with self._lock:
            self._child_pids.append(proc.pid)
            self._server_pids.setdefault(ns, []).append(proc.pid)

        return wait_port(ns, port)


@Perfman.register
class Iperf3(Perfman):
    TEST_TYPE = "iperf3"
    MODES = ["tcp", "udp"]
    GRACE_PERIOD = 2.0
    TIMEOUT_MULTIPLIER = 10.0
    PORT = 5201
    IDENT = "/usr/bin/iperf3"
    THREAD = 1

    def __init__(self, cfg: TestConfig, modes: Optional[list[str]] = None) -> None:
        super().__init__(cfg, modes)
        self.cfg.duration = 10

    def default_ns_end(self) -> int:
        return 20

    @classmethod
    def client_ident_cls(cls) -> str:
        return cls.IDENT

    @classmethod
    def server_ident_cls(cls) -> str:
        return cls.IDENT

    def env_bins(self) -> tuple[Optional[str], Optional[str]]:
        return (self.IDENT, self.IDENT)

    def connectivity_port(self) -> Optional[int]:
        return self.PORT

    def start_server(self, srv_ns: str, srv_ip: str) -> bool:
        return self._start_iperf3_server(srv_ns, self.cfg.server_cpu, self.IDENT, self.PORT)

    def build_cmd(self, ns: str, srv_ip: str, mode: str) -> str:
        base = (
            f"taskset -c {self.cfg.cpu} ip netns exec {ns} {self.IDENT} "
            f"-c {srv_ip} -P {self.THREAD} -t {self.cfg.duration}"
        )
        return f"{base} -u -b 100G" if mode == "udp" else base

    def summary_extra(self) -> list[str]:
        return [
            f"配置: {self.THREAD} 线程 / {self.cfg.duration}秒",
            f"类型: {', '.join(self._modes)}",
        ]

    def _start_iperf3_server(self, ns: str, server_cpu: str, ident: str, port: int) -> bool:
        kill_in_ns(ns, ident)

        time.sleep(0.1)

        cmd = f"taskset -c {server_cpu} ip netns exec {ns} {ident} -sD"
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with self._lock:
            self._child_pids.append(proc.pid)
            self._server_pids.setdefault(ns, []).append(proc.pid)

        return wait_port(ns, port)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="网络性能测试工具集",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("-t", "--type", choices=Perfman.types(), help="测试类型")
    parser.add_argument(
        "-m", "--modes", nargs="*", default=[], help="模式列表，可用 all 表示全部"
    )
    parser.add_argument(
        "-s", "--ns-start", type=int, default=2, help="客户端 ns 起始编号（默认 2）"
    )
    parser.add_argument(
        "-n", "--ns-end", type=int, default=0, help="客户端 ns 结束编号（0 表示默认）"
    )
    parser.add_argument("-r", "--rounds", type=int, default=1, help="测试轮数")
    parser.add_argument(
        "-p", "--parallel", type=int, default=1,
        help="最大并行数（默认 1，即串行），建议 ≤ CPU 核心数"
    )
    parser.add_argument("-l", "--list-modes", action="store_true", help="列出支持的模式")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    _ensure_deps()

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_modes:
        Perfman.list_modes(args.type)
        return

    if not args.type:
        parser.error("必须指定 -t 测试类型（除非使用 -l）")

    test = None
    try:
        test = Perfman.create(
            args.type,
            args.modes,
            args.ns_end,
            args.ns_start,
            args.rounds,
            args.parallel,
        )
        test.install_signal_handler()
        test.run()
    except (KeyboardInterrupt, TestError) as exc:
        if isinstance(exc, KeyboardInterrupt):
            print(f"{Fore.RED}\n用户中断，正在清理并退出...{Style.RESET_ALL}")
        else:
            cprint(Fore.RED, str(exc))
        if args.json and test is not None:
            print(test.to_json())
        if test is not None:
            test.ctrl_cleanup()
        sys.exit(1)

    if args.json and test is not None:
        print(test.to_json())


if __name__ == "__main__":
    main()