#!/usr/bin/env python3
"""
Drop-in ROCm/PyTorch backend for realesrgan-ncnn-vulkan.
Accepts the same CLI flags; resolves model name to a checkpoint via MODEL_MAP.

Batching: set BATCH_SIZE env var (default 8) to process N frames per GPU call.
At 720x480 VHS source in fp16, BATCH_SIZE=16-32 keeps the GPU well-fed without
exhausting 16GB VRAM (each input batch ~50MB, output ~1.6GB at BATCH_SIZE=16).

Frames are read and written on their own threads (the load and save counts of -j)
while the model runs, so the GPU does not wait for JPEG work.
"""

import argparse
import os
import sys
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from spandrel import ImageModelDescriptor, ModelLoader

MODEL_MAP = {
    "realesrgan-x4plus": "RealESRGAN_x4plus.pth",
    "realesrgan-x4plus-anime": "RealESRGAN_x4plus_anime_6B.pth",
    "realesrgan-x2plus": "RealESRGAN_x2plus.pth",
    "2x_VHS-Film": "2x_VHS-upscale-and-denoise_Film_477000_G.pth",
    "ToonVHS-1x": "ToonVHS-1x-300000_G.pth",
    "VHS-Sharpen-1x": "VHS-Sharpen-1x_46000_G.pth",
    "2x_LiveActionV1": "2xLiveActionV1_SPAN_490000.safetensors",
    "realesr-general-x4v3": "realesr-general-x4v3.safetensors",
    "realesr-animevideov3-x4": "realesr-animevideov3.safetensors",
}

JPEG_QUALITY = 95


def thread_counts(text: str) -> tuple[int, int]:
    """The load and save thread counts from realesrgan-ncnn-vulkan's load:proc:save."""
    parts = text.split(":")
    try:
        load, save = int(parts[0]), int(parts[-1])
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected load:proc:save, got {text!r}"
        ) from None
    return max(load, 1), max(save, 1)


def parse_args():
    p = argparse.ArgumentParser(
        description="ROCm Real-ESRGAN upscaler (realesrgan-ncnn-vulkan drop-in)"
    )
    p.add_argument("-i", required=True, help="Input frames directory")
    p.add_argument("-o", required=True, help="Output frames directory")
    p.add_argument("-n", required=True, help="Model name (NCNN convention)")
    p.add_argument(
        "-m",
        required=True,
        help="Models directory (unused; checkpoints resolved from script dir)",
    )
    p.add_argument("-s", type=int, default=4, help="Scale factor")
    p.add_argument(
        "-t",
        type=int,
        default=0,
        help="Tile size (0=no tiling, default for ROCm — full frame fits in VRAM at VHS res)",
    )
    p.add_argument(
        "-j",
        type=thread_counts,
        default="3:3:3",
        help="Threads load:proc:save (proc ignored)",
    )
    p.add_argument("-g", type=int, default=0, help="GPU/HIP device index")
    p.add_argument("-f", default="jpg", help="Output format extension")
    return p.parse_args()


def load_model(model_name: str, device: torch.device) -> ImageModelDescriptor:
    if model_name not in MODEL_MAP:
        print(
            f"error: model '{model_name}' is not available in the ROCm backend.\n"
            f"  Available: {', '.join(MODEL_MAP)}\n"
            f"  For other models, use UPSCALE_BACKEND=vulkan.",
            file=sys.stderr,
        )
        sys.exit(2)

    script_dir = Path(__file__).parent
    ckpt_path = script_dir / "models" / MODEL_MAP[model_name]
    if not ckpt_path.exists():
        print(
            f"error: checkpoint not found: {ckpt_path}\n"
            f"  See docs/INSTALL.md (Model weights) for where to get it.",
            file=sys.stderr,
        )
        sys.exit(2)

    dtype_name = os.environ.get("ROCM_DTYPE", "fp16").lower()
    dtype = torch.float16 if dtype_name == "fp16" else torch.float32

    loader = ModelLoader()
    descriptor = loader.load_from_file(str(ckpt_path))
    if not isinstance(descriptor, ImageModelDescriptor):
        print("error: loaded model is not a single-image descriptor", file=sys.stderr)
        sys.exit(2)

    descriptor.model.to(device=device, dtype=dtype).eval()
    return descriptor


def tile_infer(
    model: ImageModelDescriptor,
    img_tensor: torch.Tensor,
    tile_size: int,
    scale: int,
    device: torch.device,
) -> torch.Tensor:
    """Tile-based inference for a single image [1, C, H, W]."""
    pad = 10
    stride = tile_size - pad * 2
    b, c, h, w = img_tensor.shape
    out_h, out_w = h * scale, w * scale
    dtype = img_tensor.dtype

    output = torch.zeros(b, c, out_h, out_w, dtype=dtype, device=device)
    weights = torch.zeros(b, 1, out_h, out_w, dtype=dtype, device=device)

    for y in range(0, h, stride):
        for x in range(0, w, stride):
            y_end = min(y + tile_size, h)
            x_end = min(x + tile_size, w)
            tile = img_tensor[:, :, y:y_end, x:x_end]
            with torch.inference_mode():
                out_tile = model(tile)
            oy, ox = y * scale, x * scale
            output[:, :, oy : oy + out_tile.shape[2], ox : ox + out_tile.shape[3]] += (
                out_tile
            )
            weights[:, :, oy : oy + out_tile.shape[2], ox : ox + out_tile.shape[3]] += 1

    return output / weights


def read_frame(path: Path) -> torch.Tensor:
    arr = np.array(Image.open(path).convert("RGB"), dtype=np.float32) / 255.0
    return torch.from_numpy(arr).permute(2, 0, 1)


def to_pixels(batch: torch.Tensor) -> np.ndarray:
    """[N, C, H, W] in 0..1 to 8-bit [N, H, W, C].

    Done on the model's device, so a quarter as many bytes come back from the GPU.
    """
    pixels = batch.float().clamp(0, 1).mul(255).to(torch.uint8)
    return pixels.permute(0, 2, 3, 1).cpu().numpy()


def save_frame(pixels: np.ndarray, path: Path):
    Image.fromarray(pixels).save(str(path), quality=JPEG_QUALITY)


def upscale_batch(
    tensors: list,
    model: ImageModelDescriptor,
    tile_size: int,
    scale: int,
    device: torch.device,
) -> np.ndarray:
    dtype = next(model.model.parameters()).dtype
    with torch.inference_mode():
        if tile_size > 0:
            # Tiled path: process one at a time (tiling doesn't batch cleanly)
            outputs = [
                tile_infer(
                    model, t.unsqueeze(0).to(device, dtype), tile_size, scale, device
                )
                for t in tensors
            ]
            return np.concatenate([to_pixels(out) for out in outputs])
        # Full-frame batched path: stack all frames, one GPU call
        return to_pixels(model(torch.stack(tensors).to(device, dtype)))


def upscale_frames(
    frames: list,
    out_dir: Path,
    out_ext: str,
    batch_size: int,
    threads: tuple[int, int],
    upscale,
):
    """Read ahead one batch, run upscale on each, and save behind it.

    At most two frames per save thread wait to be written, so memory stays bounded.
    A frame that cannot be read or written stops the run with its error.
    """
    load_threads, save_threads = threads
    batches = [frames[i : i + batch_size] for i in range(0, len(frames), batch_size)]
    total, done, saving = len(frames), 0, deque()
    with (
        ThreadPoolExecutor(load_threads) as loader,
        ThreadPoolExecutor(save_threads) as saver,
    ):

        def read(batch):
            return [loader.submit(read_frame, p) for p in batch]

        ahead = read(batches[0])
        for number, batch in enumerate(batches):
            loading = ahead
            ahead = read(batches[number + 1]) if number + 1 < len(batches) else []
            pixels = upscale([f.result() for f in loading])
            for path, frame in zip(batch, pixels, strict=True):
                target = out_dir / f"{path.stem}.{out_ext}"
                saving.append(saver.submit(save_frame, frame, target))
                while len(saving) > 2 * save_threads:
                    saving.popleft().result()
            done += len(batch)
            if done % 200 == 0 or done == total:
                print(f"  {done}/{total}", flush=True)
        while saving:
            saving.popleft().result()


def main():
    args = parse_args()

    batch_size = int(os.environ.get("BATCH_SIZE", "8"))

    os.environ["HIP_VISIBLE_DEVICES"] = str(args.g)
    device = torch.device(f"cuda:{args.g}" if torch.cuda.is_available() else "cpu")
    if device.type == "cpu":
        print(
            "warning: ROCm GPU not detected, falling back to CPU (slow)",
            file=sys.stderr,
        )

    model = load_model(args.n, device)

    in_dir = Path(args.i)
    out_dir = Path(args.o)
    out_dir.mkdir(parents=True, exist_ok=True)

    frames = sorted(in_dir.glob(f"*.{args.f}"))
    if not frames:
        frames = sorted(in_dir.glob("*.jpg"))
    if not frames:
        print(f"error: no frames found in {in_dir}", file=sys.stderr)
        sys.exit(1)

    total = len(frames)
    mode = f"tile={args.t}" if args.t > 0 else f"batch={batch_size} (full-frame)"
    print(
        f"  [{args.n}] {total} frames  {mode}  scale={args.s}x  device={device}",
        flush=True,
    )

    upscale_frames(
        frames,
        out_dir,
        args.f,
        batch_size,
        args.j,
        lambda tensors: upscale_batch(tensors, model, args.t, args.s, device),
    )


if __name__ == "__main__":
    main()
