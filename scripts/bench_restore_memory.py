"""Cold restore → checkpoint → close → restore on a disposable copy.

Run from the repo root with python -m scripts.bench_restore_memory WORLD_DIR RUN_DIR.
The store never opens the source. No workers, model calls or checkpoint on close.
"""
import argparse
import ctypes
import gc
import os
import resource
import shutil
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from functools import wraps
from pathlib import Path
from unittest.mock import patch

from pns.models.session import SessionState
from pns.runtime.autonomy.audit import ScriptedAuditor
from pns.runtime.persistence import (
    CheckpointPolicy, FileWorldStore, PersistentWorld, RuntimeAdapters,
    WorldArchive, WorldLifecycleService, archive,
)


def high_water():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if sys.platform == "darwin" else rss * 1024


def report_footprint():
    # Darwin can compress pages out of RSS. Report a separate lifetime metric
    # for capacity planning, never mix it into the RSS samples.
    if sys.platform == "darwin":
        # sys/resource.h: rusage_info_v4, UUID (16 bytes) then 35 uint64s.
        usage = (ctypes.c_uint64 * 37)()
        if ctypes.CDLL(None).proc_pid_rusage(os.getpid(), 4, usage) == 0:
            print(f"lifetime peak phys_footprint={usage[30] / 2**20:.1f} MiB", flush=True)


def rss_reader():
    try:
        import psutil
    except ImportError:
        if sys.platform == "darwin":
            # PROC_PIDTASKINFO: virtual size, resident size, then task counters.
            info = ctypes.CDLL(None).proc_pidinfo

            def read():
                buf = (ctypes.c_uint64 * 12)()
                if info(os.getpid(), 4, 0, buf, ctypes.sizeof(buf)) != ctypes.sizeof(buf):
                    raise OSError("proc_pidinfo failed")
                return buf[1]
            return read
        page_size = os.sysconf("SC_PAGE_SIZE")
        return lambda: int(Path("/proc/self/statm").read_text().split()[1]) * page_size
    process = psutil.Process()
    return lambda: process.memory_info().rss


@contextmanager
def measure():
    # Parent phases include their children. ru_maxrss catches new highs even
    # inside a GIL-holding JSON call. Other peaks are sampled lower bounds.
    read = rss_reader()
    active = []
    stop = threading.Event()

    def sample():
        while not stop.wait(0.02):
            frames = active.copy()
            rss = read()
            for frame in frames:
                frame[0] = max(frame[0], rss)

    @contextmanager
    def phase(name):
        start = time.monotonic()
        before = high_water()
        peak = [read()]
        active.append(peak)
        try:
            yield
        finally:
            active.pop()
            after = high_water()
            maximum = max(peak[0], read(), after if after > before else 0)
            print(f"{name:22} peak={maximum / 2**20:8.1f} MiB  "
                  f"hwm={after / 2**20:8.1f} MiB  {time.monotonic()-start:6.2f}s", flush=True)

    def instrument(owner, method, label):
        fn = getattr(owner, method)

        @wraps(fn)
        def timed(*args, **kwargs):
            with phase(label):
                return fn(*args, **kwargs)

        # Keep already bound class methods bound. No Mock call history holding inputs.
        return patch.object(owner, method, timed)

    thread = threading.Thread(target=sample, daemon=True)
    thread.start()
    try:
        with ExitStack() as stack:
            for target in (
                (FileWorldStore, "load", "load"),
                (WorldArchive, "from_dict", "archive.from_dict"),
                (WorldArchive, "attach_history", "attach_history"),
                (WorldArchive, "restore_state", "restore_state"),
                (SessionState, "from_dict", "session.from_dict"),
                (archive, "verify_world2_history", "world2 replay"),
                (SessionState, "publish", "publish"),
                (PersistentWorld, "checkpoint", "checkpoint"),
                (PersistentWorld, "close", "close"),
            ):
                stack.enter_context(instrument(*target))
            yield phase
    finally:
        stop.set()
        thread.join()


def run(root, name):
    service = WorldLifecycleService(FileWorldStore(root))
    policy = CheckpointPolicy(on_close=False)
    saved = None
    with measure() as phase:
        for number in (1, 2):
            print(f"restore #{number}", flush=True)
            with phase("restore total"):
                world = service.restore(
                    name, adapters=RuntimeAdapters(auditor=ScriptedAuditor()),
                    checkpoint_policy=policy, start=False,
                )
            report_footprint()
            try:
                print(f"revision={world.revision} events={len(world.state.events)}", flush=True)
                if number == 1:
                    saved = world.revision + 1
                    world.checkpoint()
                    report_footprint()
                if world.revision != saved:
                    raise RuntimeError("checkpoint revision mismatch")
            finally:
                world.close()
            del world
            gc.collect()
    print(f"complete peak={high_water() / 2**20:.1f} MiB")
    report_footprint()


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("source", type=Path)
    args.add_argument("run_dir", type=Path)
    options = args.parse_args()
    source = options.source.resolve(strict=True)
    root = options.run_dir.resolve()
    if root.is_relative_to(source):
        args.error("run directory must be outside the source")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        copy = Path(scratch) / source.name
        copy.mkdir()
        shutil.copyfile(source / "world.json", copy / "world.json")
        if (source / "history").is_dir():
            shutil.copytree(source / "history", copy / "history")
        print(sys.version, sys.platform, source.name, (copy / "world.json").stat().st_size, flush=True)
        run(scratch, source.name)


if __name__ == "__main__":
    main()
