"""Parallel Tesseract execution with sequential PDF rendering."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import os
from pathlib import Path
import subprocess
import tempfile
import time

from .local_runtime import absolute_executable

from .local_runtime import absolute_executable


def available_cpus():
    """Use every CPU available to the current process."""
    counts = [os.cpu_count() or 1]
    process_count = getattr(os, "process_cpu_count", lambda: None)()
    if process_count:
        counts.append(process_count)
    if hasattr(os, "sched_getaffinity"):
        try:
            counts.append(len(os.sched_getaffinity(0)))
        except OSError:
            pass
    if os.name == "nt":
        try:
            import ctypes
            mask, system = ctypes.c_size_t(), ctypes.c_size_t()
            kernel = ctypes.windll.kernel32
            kernel.GetCurrentProcess.restype = ctypes.c_void_p
            if kernel.GetProcessAffinityMask(ctypes.c_void_p(kernel.GetCurrentProcess()),
                                             ctypes.byref(mask), ctypes.byref(system)):
                # Legacy affinity masks can describe only one group on >64-CPU
                # hosts, so prefer process_cpu_count there if it is available.
                if counts[0] <= 64 or not process_count:
                    counts.append(bin(mask.value).count("1"))
        except (AttributeError, OSError):
            pass
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            q, p = int(quota), int(period)
            if q > 0 and p > 0:
                counts.append((q + p - 1) // p)
    except (OSError, ValueError):
        pass
    return max(1, min(n for n in counts if n > 0))


def _available_memory():
    sizes = []
    if os.name == "nt":
        try:
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                    (name, ctypes.c_uint64) for name in
                    ("total_phys", "avail_phys", "total_page", "avail_page",
                     "total_virtual", "avail_virtual", "avail_extended")]
            status = MemoryStatus()
            status.length = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                sizes.append(status.avail_phys)
        except (AttributeError, OSError):
            pass
    else:
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    sizes.append(int(line.split()[1]) * 1024)
                    break
        except (OSError, ValueError):
            try:
                sizes.append(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
            except (AttributeError, OSError, ValueError):
                pass
        try:
            maximum = Path("/sys/fs/cgroup/memory.max").read_text().strip()
            if maximum != "max":
                used = int(Path("/sys/fs/cgroup/memory.current").read_text())
                sizes.append(max(0, int(maximum) - used))
        except (OSError, ValueError):
            pass
    return min(sizes) if sizes else None


def run_ocr_windows(jobs, render, command, deadline, issues, *, image_stdin=False, cwd=None):
    """Render on the caller thread, run OCR in parallel, yield in input order.

    `render(job, filename)` writes one tile and returns its coordinate metadata.
    `command(filename)` builds a subprocess argument list. Nonzero exits are
    returned to the caller; per-tile timeouts are recorded and skipped.
    """
    jobs = list(jobs)
    if not jobs:
        return
    cpus = available_cpus()
    workers = min(cpus, len(jobs))
    memory = _available_memory()
    if memory is not None:
        # Leave most available RAM to the OS, the PDF preview, and raster export.
        # Allow for a model and temporary buffers even though tiles are small.
        workers = min(workers, max(1, memory // (256 * 1024 * 1024)))
    omp_threads = str(max(1, cpus // workers))
    env = {**os.environ, "OMP_THREAD_LIMIT": omp_threads, "OMP_NUM_THREADS": omp_threads}

    def run(argv, filename):
        try:
            left = deadline - time.monotonic()
            if left <= 0:
                return None, "час на частину фрагментів вичерпано"
            png=Path(filename).read_bytes() if image_stdin else None
            command=[absolute_executable(argv[0]),*argv[1:]]
            # The selected OCR runtime is local; map tiles are inputs, not commands.
            return subprocess.run(command,input=png,cwd=cwd,capture_output=True,timeout=min(9,left),env=env,  # nosec B603
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)), None
        except subprocess.TimeoutExpired:
            return None, "пропущено повільний фрагмент"
        finally:
            Path(filename).unlink(missing_ok=True)

    def remember(issue):
        if issue not in issues:
            issues.append(issue)

    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {}
        ready = {}
        submit_index = output_index = 0
        out_of_time = False
        while pending or (submit_index < len(jobs) and not out_of_time):
            # Refill whichever worker finishes next, not merely the worker
            # handling the earliest tile. Results are buffered for stable order.
            while len(pending) < workers and submit_index < len(jobs) and not out_of_time:
                if time.monotonic() >= deadline:
                    remember("час на частину фрагментів вичерпано")
                    out_of_time = True
                    break
                filename = str(Path(folder) / f"edge-{submit_index}.png")
                metadata = render(jobs[submit_index], filename)
                future = pool.submit(run, command(filename), filename)
                pending[future] = (submit_index, metadata)
                submit_index += 1
            if pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    i, metadata = pending.pop(future)
                    ready[i] = metadata, future
            while output_index in ready:
                metadata, future = ready.pop(output_index)
                output_index += 1
                result, issue = future.result()
                if issue:
                    remember(issue)
                else:
                    yield metadata, result
