import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

import psutil

OUTPUT_LIMIT = 4 * 1024 * 1024


def execute(command, cwd, stdin_path, seconds, memory_mb, cancel=None, output_path=None, measure_cpu=False):
    """Measure wall time, or kernel CPU usage on macOS, plus sampled RSS."""
    measure_cpu = measure_cpu and sys.platform == 'darwin'
    args = [str(x) for x in command]
    if os.name == 'posix':
        args = [sys.executable, str(Path(__file__).with_name('limit_exec.py')),
                str(seconds), str(memory_mb)] + args
    captured = [bytearray(), bytearray()]
    overflow = threading.Event()
    finished = threading.Event()
    stop_sampling = threading.Event()
    samples_lock = threading.Lock()
    finished_at = None
    wait_error = None
    final_cpu = 0.0
    launcher_cpu = None
    peak_cpu = 0.0
    has_children = False
    peak = 0
    verdict = None
    timeout_reason = None
    known = {}
    memory_scope = 'tree'
    with ExitStack() as stack:
        timing_read = timing_write = None
        popen_options = {}
        if measure_cpu:
            timing_read, timing_write = os.pipe()
            stack.callback(os.close, timing_read)
            os.set_blocking(timing_read, False)
            args[4:4] = ['--cpu-baseline', str(timing_write)]
            popen_options['pass_fds'] = (timing_write,)
        # A CPU limit still needs a separate wall-time backstop for blocking
        # programs and for environments where live CPU sampling is unavailable.
        wall_seconds = max(2 * seconds, seconds + 2) if measure_cpu else seconds
        start = time.monotonic()
        deadline = start + wall_seconds
        try:
            with open(stdin_path, 'rb') as source:
                proc = subprocess.Popen(args, cwd=cwd, stdin=source, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, start_new_session=os.name == 'posix',
                                        env={k: v for k, v in os.environ.items()
                                             if k in ('PATH', 'SYSTEMROOT', 'SystemRoot', 'WINDIR', 'TEMP', 'TMP',
                                                      'LANG', 'HOME', 'TMPDIR')}, **popen_options)
        finally:
            if timing_write is not None:
                os.close(timing_write)

        def read_launcher_cpu():
            nonlocal launcher_cpu
            if timing_read is not None and launcher_cpu is None:
                try:
                    data = os.read(timing_read, 128)
                except BlockingIOError:
                    return
                if data:
                    launcher_cpu = float(data)

        def wait_for_exit():
            nonlocal finished_at, final_cpu, wait_error
            try:
                if measure_cpu:
                    # wait4 reaps the child and returns its exact CPU consumption,
                    # including short-lived programs that sampling would miss.
                    _, status, usage = os.wait4(proc.pid, 0)
                    final_cpu = usage.ru_utime + usage.ru_stime
                    proc.returncode = os.waitstatus_to_exitcode(status)
                else:
                    proc.wait()
            except OSError as error:
                wait_error = error
            finally:
                finished_at = time.monotonic()
                finished.set()

        def drain(pipe, target):
            try:
                while True:
                    chunk = os.read(pipe.fileno(), 65536)
                    if not chunk:
                        break
                    room = OUTPUT_LIMIT - len(target)
                    target.extend(chunk[:max(0, room)])
                    if len(chunk) > room:
                        overflow.set()
            except (OSError, ValueError):
                pass
            finally:
                pipe.close()

        def sample_resources():
            nonlocal peak, peak_cpu, has_children, memory_scope
            try:
                parent = psutil.Process(proc.pid)
            except (psutil.Error, OSError):
                return
            while not stop_sampling.is_set() and not finished.is_set():
                try:
                    members = [parent]
                    if memory_scope == 'tree':
                        try:
                            members += parent.children(recursive=True)
                        except (psutil.Error, OSError):
                            memory_scope = 'process'
                    rss = 0
                    cpu = 0.0
                    for member in members:
                        try:
                            rss += member.memory_info().rss
                        except (psutil.Error, OSError):
                            pass
                        if measure_cpu:
                            try:
                                usage = member.cpu_times()
                                cpu += usage.user + usage.system
                            except (psutil.Error, OSError):
                                pass
                    with samples_lock:
                        known.update((member.pid, member) for member in members)
                        peak = max(peak, rss)
                        peak_cpu = max(peak_cpu, cpu)
                        has_children = has_children or len(members) > 1
                except (psutil.Error, OSError):
                    pass
                if output_path is not None:
                    try:
                        if output_path.stat().st_size > OUTPUT_LIMIT:
                            overflow.set()
                    except OSError:
                        pass
                stop_sampling.wait(0.005)

        # Only this thread reaps the child and records the exit time. Resource
        # sampling (especially process-tree enumeration on macOS) can stall.
        waiter = threading.Thread(target=wait_for_exit, daemon=True)
        sampler = threading.Thread(target=sample_resources, daemon=True)
        threads = [threading.Thread(target=drain, args=(pipe, captured[i]), daemon=True)
                   for i, pipe in enumerate((proc.stdout, proc.stderr))]
        waiter.start()
        for thread in threads:
            thread.start()
        sampler.start()
        try:
            while not finished.is_set():
                current = time.monotonic()
                read_launcher_cpu()
                if cancel is not None and cancel.is_set():
                    verdict = 'CANCELLED'
                elif current >= deadline:
                    # The waiter may have observed an exit during this check.
                    if finished_at is not None and finished_at <= deadline:
                        break
                    verdict = 'TLE'
                    timeout_reason = 'wall'
                elif measure_cpu and launcher_cpu is not None and peak_cpu - launcher_cpu > seconds + 0.005:
                    verdict = 'TLE'
                    timeout_reason = 'cpu'
                elif memory_mb and peak > memory_mb * 1024**2:
                    verdict = 'MLE'
                elif overflow.is_set():
                    verdict = 'OLE'
                if verdict:
                    break
                finished.wait(min(0.005, max(0, deadline - current)))
        finally:
            stop_sampling.set()
            # Always clean up descendants, including after the parent exits normally.
            if os.name == 'posix':
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            if not finished.is_set():
                if measure_cpu:
                    # Popen.kill() may poll/reap the child itself, racing wait4.
                    try:
                        os.kill(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
            sampler.join(timeout=1)
            with samples_lock:
                members = list(known.values())
            for member in reversed(members):
                try:
                    member.kill()
                except (psutil.Error, OSError):
                    pass
            waiter.join()
            for thread in threads:
                thread.join(timeout=1)
        read_launcher_cpu()
    if wait_error is not None:
        raise wait_error
    wall_elapsed = finished_at - start
    if measure_cpu:
        # Use the exact final usage for a normal single-process solution.
        # Samples also cover children that may not have been reaped by it.
        total_cpu = max(final_cpu, peak_cpu) if has_children else final_cpu
        measured = max(0.0, total_cpu - launcher_cpu) if launcher_cpu is not None else 0.0
    else:
        measured = wall_elapsed
    if verdict is None:
        if measure_cpu and launcher_cpu is not None and measured > seconds:
            verdict, timeout_reason = 'TLE', 'cpu'
        elif wall_elapsed > wall_seconds:
            verdict, timeout_reason = 'TLE', 'wall'
    if output_path is not None:
        try:
            if output_path.stat().st_size > OUTPUT_LIMIT:
                overflow.set()
        except OSError:
            pass
    if not verdict:
        if memory_mb and peak > memory_mb * 1024**2:
            verdict = 'MLE'
        elif measure_cpu and launcher_cpu is None:
            verdict = 'RE'
            captured[1].extend(b'\nCPU timing launcher did not report its baseline.\n')
        else:
            verdict = 'OLE' if overflow.is_set() else ('OK' if proc.returncode == 0 else 'RE')
    return dict(status=verdict, exit_code=proc.returncode, time_ms=round(measured * 1000, 1),
                time_basis='cpu' if measure_cpu else 'wall', wall_time_ms=round(wall_elapsed * 1000, 1),
                timeout_reason=timeout_reason,
                memory_mb=round(peak / 1024**2, 2), memory_scope=memory_scope, stdout=bytes(captured[0]),
                stderr=bytes(captured[1]))
