"""Compare a stopped world's complete cold state across revisions and checkpoint.

Run python scripts/verify_restore_equivalence.py WORLD_DIR RUN_DIR --base origin/main.
Use trusted Git revisions only. This is deliberately separate from RSS measurement.
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GROUPS = {
    **{name: (name,) for name in (
        "events", "exposures", "observations", "scheduler", "agency", "memory", "world_state"
    )},
    "histories": ("histories", "pending_corrections"),
    "time": ("anchor", "time_events", "catch_up_target", "catch_up_operations"),
    "content": ("content", "cognition", "rhythm_dispositions"),
    "picshare": ("consumed_browse_obs_index", "claimed_browse_wake"),
}
SECTIONS = (*GROUPS, "session")


def snapshot(state, output):
    # Canonical object keys, original array order and distinct JSON scalar spellings.
    # Keep the canonical files only inside the private scratch directory for diagnostics.
    output.mkdir()
    data = state.to_dict()
    for section in SECTIONS:
        part = data if section == "session" else {
            key: data.pop(key) for key in GROUPS[section] if key in data
        }
        with (output / section).open("w", encoding="utf-8", newline="") as stream:
            json.dump(part, stream, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"))
        del part
    print(output.name, "events", len(state.events), flush=True)


def first_difference(a, b, path="$"):
    if type(a) is not type(b):
        return path
    if isinstance(a, dict):
        for key in sorted(a.keys() | b.keys()):
            child = f"{path}.{key}"
            if key not in a or key not in b:
                return child
            diff = first_difference(a[key], b[key], child)
            if diff:
                return diff
    elif isinstance(a, list):
        for index, (left, right) in enumerate(zip(a, b)):
            diff = first_difference(left, right, f"{path}[{index}]")
            if diff:
                return diff
        if len(a) != len(b):
            return f"{path}[{min(len(a), len(b))}]"
    elif a != b or (isinstance(a, float) and repr(a) != repr(b)):
        return path


def compare(directory):
    ok = True
    for section in SECTIONS:
        files = [directory / stage / section for stage in ("base", "head", "reloaded")]
        hashes = []
        for file in files:
            with file.open("rb") as stream:
                hashes.append(hashlib.file_digest(stream, "sha256").hexdigest())
        if len(set(hashes)) == 1:
            print(section, "OK", hashes[0])
            continue
        ok = False
        for file, digest in zip(files[1:], hashes[1:]):
            if digest != hashes[0]:
                with files[0].open("rb") as left, file.open("rb") as right:
                    print(section, "base !=", file.parent.name,
                          first_difference(json.load(left), json.load(right)), flush=True)
    return ok


def worker(directory, name, stage):
    # -I keeps the checkout and PYTHONPATH out of the worker's import path.
    sys.path.insert(0, str(Path.cwd()))
    from pns.runtime.autonomy.audit import ScriptedAuditor
    from pns.runtime.persistence import (
        CheckpointPolicy, FileWorldStore, RuntimeAdapters, WorldArchive, WorldLifecycleService,
    )

    store = FileWorldStore(directory / "worlds")
    if stage != "head":
        archive = store.load(name)
        print(stage, "revision", archive.revision, flush=True)
        if stage == "reloaded" and archive.revision != int((directory / "revision").read_text()):
            raise RuntimeError("checkpoint revision mismatch")
        state = archive.restore_state()
        del archive
        snapshot(state, directory / stage)
        return

    restore = WorldArchive.restore_state

    def capture_cold(archive):
        state = restore(archive)
        snapshot(state, directory / stage)
        return state

    with patch.object(WorldArchive, "restore_state", capture_cold):
        world = WorldLifecycleService(store).restore(
            name, adapters=RuntimeAdapters(auditor=ScriptedAuditor()),
            checkpoint_policy=CheckpointPolicy(on_close=False), start=False,
        )
    try:
        revision = world.revision
        print(stage, "revision", revision, flush=True)
        world.checkpoint()
        if world.revision != revision + 1:
            raise RuntimeError("checkpoint did not advance one revision")
        (directory / "revision").write_text(str(world.revision))
    finally:
        world.close()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def export_runtime(ref, destination):
    commit = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    print(ref, commit, flush=True)
    for path in git("ls-tree", "-rz", "--name-only", commit, "pns").decode().split("\0"):
        if path:
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(git("show", f"{commit}:{path}"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    root = args.run_dir.resolve()
    if root.is_relative_to(source):
        parser.error("run directory must be outside the source")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        directory = Path(scratch)
        copy = directory / "worlds" / source.name
        copy.mkdir(parents=True)
        shutil.copyfile(source / "world.json", copy / "world.json")
        if (source / "history").is_dir():
            shutil.copytree(source / "history", copy / "history")
        print(sys.version, sys.platform, source.name, flush=True)
        export_runtime(args.base, directory / "baseline")
        export_runtime("HEAD", directory / "candidate")
        for stage in ("base", "head", "reloaded"):
            print("restoring", stage, flush=True)
            subprocess.run(
                [sys.executable, "-IB", "-c",
                 "import runpy, sys; from pathlib import Path; "
                 "runpy.run_path(sys.argv[1])['worker'](Path(sys.argv[2]), *sys.argv[3:])",
                 str(Path(__file__).resolve()), str(directory), source.name, stage],
                cwd=directory / ("baseline" if stage == "base" else "candidate"), check=True,
            )
        return 0 if compare(directory) else 1


if __name__ == "__main__":
    sys.exit(main())
