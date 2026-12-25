#!/usr/bin/env python3
"""Convert a .pth upscale checkpoint to safetensors inside a bubblewrap sandbox.

    ~/opt/realesrgan-rocm/venv/bin/python -I convert_model.py INPUT.pth OUTPUT_DIR

A .pth file is a pickle and can run code when it is loaded, so the loading happens with
no network, no home folder and a read-only system, venv and input, using torch's
weights_only unpickler. Only tensors are kept. A file that does not load, or that spandrel
does not recognise as a single-image model, is rejected.

The sandbox writes into a fresh staging folder, never into OUTPUT_DIR. Everything it
produces is untrusted: only <stem>.safetensors is moved out, if it is a regular file and
nothing has that name yet, and only checked fields of its report are printed. Size and
SHA-256 are computed outside.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

INSIDE_FLAG = "--inside-sandbox"
TIMEOUT_SECONDS = 600
ERROR_TAIL = 500


class Rejected(Exception):
    pass


def sandbox_command(command, read_only: dict[Path, str], writable: Path) -> list[str]:
    """Wrap command in bwrap. read_only maps host paths to their path inside; writable is /out."""
    args = [
        "bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
    ]
    args += ["--ro-bind", "/usr", "/usr"]
    for name in ("bin", "lib", "lib64"):
        args += ["--symlink", f"usr/{name}", f"/{name}"]
    args += ["--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache"]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    args += ["--ro-bind", sys.prefix, sys.prefix]
    for host, inside in read_only.items():
        args += ["--ro-bind", str(host.resolve()), inside]
    args += ["--bind", str(writable.resolve()), "/out"]
    args += ["--remount-ro", "/", "--chdir", "/"]
    return [*args, "--", *command]


def select_tensors(checkpoint):
    """Return (tensors, the key they came from, how many entries were left out)."""
    import torch

    if not isinstance(checkpoint, dict):
        raise Rejected("the checkpoint is not a dictionary")
    key = next((k for k in ("params_ema", "params") if k in checkpoint), None)
    state = checkpoint if key is None else checkpoint[key]
    if not isinstance(state, dict):
        raise Rejected(f"'{key}' is not a dictionary")
    tensors = {
        name: value.detach().clone().contiguous()
        for name, value in state.items()
        if isinstance(value, torch.Tensor)
    }
    if not tensors:
        raise Rejected("no tensors found")
    return tensors, key or "root", len(state) - len(tensors)


def convert(source: Path, out_dir: Path) -> dict:
    """Load source, write <stem>.safetensors into out_dir and describe the model."""
    import torch
    from safetensors.torch import save_file
    from spandrel import ImageModelDescriptor, ModelLoader

    target = out_dir / f"{source.stem}.safetensors"
    if target.exists():
        raise Rejected(f"{target.name} already exists")
    checkpoint = torch.load(source, map_location="cpu", weights_only=True)
    tensors, tensors_from, dropped = select_tensors(checkpoint)

    partial = out_dir / f"{source.stem}.partial.safetensors"
    try:
        save_file(tensors, partial)
        descriptor = ModelLoader().load_from_file(partial)
        if not isinstance(descriptor, ImageModelDescriptor):
            raise Rejected("not a single-image model")
        partial.rename(target)
    finally:
        partial.unlink(missing_ok=True)

    return {
        "architecture": descriptor.architecture.id,
        "scale": descriptor.scale,
        "input_channels": descriptor.input_channels,
        "output_channels": descriptor.output_channels,
        "tensors_from": tensors_from,
        "dropped": dropped,
    }


def clean(text: str) -> str:
    """The end of the sandbox's error text, printable characters only."""
    return "".join(
        c for c in text[-ERROR_TAIL:] if c.isprintable() or c == "\n"
    ).strip()


def read_report(output: str) -> dict:
    """Take the expected fields, and nothing else, from the sandbox's last line of output."""
    lines = output.strip().splitlines()
    try:
        raw = json.loads(lines[-1])
    except (IndexError, ValueError, RecursionError):
        raise Rejected("the sandbox gave no readable report") from None

    def valid(name, value):
        if name == "architecture":
            return isinstance(value, str) and re.fullmatch(
                r"[A-Za-z0-9_-]{1,32}", value
            )
        if name == "tensors_from":
            return value in ("params_ema", "params", "root")
        return type(value) is int and 0 <= value <= 100_000

    names = ("architecture", "scale", "input_channels", "output_channels")
    names += ("tensors_from", "dropped")
    if not isinstance(raw, dict) or not all(valid(n, raw.get(n)) for n in names):
        raise Rejected("the sandbox's report has missing or unexpected values")
    return {name: raw[name] for name in names}


def publish(staged: Path, target: Path) -> dict:
    """Move the one expected file out of staging, never over an existing one."""
    try:
        mode = os.lstat(staged).st_mode
    except OSError:
        raise Rejected("the sandbox produced no model file") from None
    if not stat.S_ISREG(mode):
        raise Rejected("the sandbox's model file is not a regular file")
    try:
        os.link(staged, target)
    except FileExistsError:
        raise Rejected(f"{target.name} already exists") from None
    target.chmod(0o644)
    data = target.read_bytes()
    return {
        "file": target.name,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def remove_staging(staging: Path) -> None:
    """The sandbox may have left unreadable folders; open them up, then delete everything."""
    os.chmod(staging, 0o700)
    for folder, subfolders, _ in os.walk(staging):
        for name in subfolders:
            path = os.path.join(folder, name)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
    shutil.rmtree(staging)


def run_sandboxed(
    source: Path, out_dir: Path, command=None, timeout=TIMEOUT_SECONDS
) -> dict:
    """Convert source in the sandbox and publish the result into out_dir.

    command replaces the converter run inside the sandbox; the tests use it to play a
    checkpoint that has taken over.
    """
    if source.suffix != ".pth" or not source.is_file():
        raise Rejected(f"{source} is not a .pth file")
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"{source.stem}.safetensors"
    inside_source = f"/in/{source.name}"
    script = "/app/convert_model.py"
    if command is None:
        command = [sys.executable, "-I", script, INSIDE_FLAG, inside_source, "/out"]
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=out_dir))
    try:
        wrapped = sandbox_command(
            command,
            read_only={Path(__file__): script, source: inside_source},
            writable=staging,
        )
        try:
            done = subprocess.run(
                wrapped,
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise Rejected(f"the sandbox timed out after {timeout} s") from None
        if done.returncode != 0:
            raise Rejected(
                f"sandbox exit {done.returncode}; its untrusted output ends:\n{clean(done.stderr)}"
            )
        report = read_report(done.stdout)
        return {**publish(staging / name, out_dir / name), **report}
    finally:
        remove_staging(staging)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], allow_abbrev=False
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("out_dir", type=Path)
    parser.add_argument(INSIDE_FLAG, action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    inside_paths = (Path("/in"), Path("/out"))
    if args.inside_sandbox and (args.source.parent, args.out_dir) != inside_paths:
        parser.error(f"{INSIDE_FLAG} is only for use inside the sandbox")
    try:
        run = convert if args.inside_sandbox else run_sandboxed
        report = run(args.source, args.out_dir)
    except Rejected as error:  # other failures also exit non-zero; no fallback
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
