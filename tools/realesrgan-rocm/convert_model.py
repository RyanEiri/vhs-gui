#!/usr/bin/env python3
"""Convert a .pth upscale checkpoint to safetensors inside a bubblewrap sandbox.

    ~/opt/realesrgan-rocm/venv/bin/python -I convert_model.py INPUT.pth OUTPUT_DIR

A .pth file is a pickle and can run code when it is loaded, so the loading happens with
no network, no home folder, a read-only system, venv and input, and one writable folder that
outlives the sandbox (OUTPUT_DIR; /tmp is private and in memory), using torch's weights_only unpickler. Only tensors are kept. A file that
does not load, or that spandrel does not recognise as a single-image model, is rejected.
"""

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

INSIDE_FLAG = "--inside-sandbox"


class Rejected(Exception):
    pass


def sandbox_command(command, read_only: dict[Path, str], writable: Path) -> list[str]:
    """Wrap command in bwrap. read_only maps host paths to their path inside; writable is /out."""
    args = [
        "bwrap",
        "--unshare-all",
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
    """Return (tensors, the key they came from, names of the entries left out)."""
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
    dropped = sorted(str(name) for name in state if name not in tensors)
    return tensors, key or "root", dropped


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
        "file": target.name,
        "bytes": target.stat().st_size,
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "architecture": descriptor.architecture.id,
        "scale": descriptor.scale,
        "input_channels": descriptor.input_channels,
        "output_channels": descriptor.output_channels,
        "tensors_from": tensors_from,
        "dropped": dropped,
    }


def run_sandboxed(source: Path, out_dir: Path) -> int:
    if source.suffix != ".pth" or not source.is_file():
        print(f"rejected: {source} is not a .pth file", file=sys.stderr)
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    inside_source = f"/in/{source.name}"
    script = "/app/convert_model.py"
    command = sandbox_command(
        [sys.executable, "-I", script, INSIDE_FLAG, inside_source, "/out"],
        read_only={Path(__file__): script, source: inside_source},
        writable=out_dir,
    )
    return subprocess.run(command, check=False).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path)
    parser.add_argument("out_dir", type=Path)
    parser.add_argument(INSIDE_FLAG, action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.inside_sandbox:
        return run_sandboxed(args.source, args.out_dir)
    try:
        report = convert(args.source, args.out_dir)
    except Rejected as error:  # other failures also exit non-zero; no fallback
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
