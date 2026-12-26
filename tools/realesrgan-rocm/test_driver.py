"""Run with the ROCm venv: venv/bin/python -m unittest test_driver (from this folder)."""

import contextlib
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import driver
import numpy as np
import torch
from PIL import Image

FRAMES = 11


class Doubler(torch.nn.Module):
    """A stand-in 2x model whose output leaves 0..1, so clamping and truncation matter."""

    def __init__(self):
        super().__init__()
        self.gain = torch.nn.Parameter(torch.tensor(1.2))

    def forward(self, batch):
        big = torch.nn.functional.interpolate(batch, scale_factor=2, mode="bilinear")
        return big * self.gain - 0.1


class Descriptor:
    def __init__(self):
        self.model = Doubler()

    def __call__(self, batch):
        return self.model(batch)


def expected_bytes(path: Path) -> bytes:
    """One frame at a time, exactly as the first driver did it."""
    source = np.array(Image.open(path).convert("RGB"), dtype=np.float32) / 255.0
    tensor = torch.from_numpy(source).permute(2, 0, 1).unsqueeze(0)
    with torch.inference_mode():
        out = Descriptor()(tensor)[0]
    array = out.permute(1, 2, 0).float().clamp(0, 1).numpy()
    buffer = io.BytesIO()
    Image.fromarray((array * 255).astype(np.uint8)).save(buffer, "JPEG", quality=95)
    return buffer.getvalue()


class DriverTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.source = Path(holder.name) / "frames"
        self.out = Path(holder.name) / "frames_up"
        self.source.mkdir()
        noise = np.random.default_rng(0)
        for number in range(FRAMES):
            pixels = noise.integers(0, 256, (24, 32, 3), dtype=np.uint8)
            Image.fromarray(pixels).save(self.source / f"{number:05d}.jpg", quality=95)

    def run_driver(self, *extra, batch_size="4"):
        argv = ["driver.py", "-i", str(self.source), "-o", str(self.out)]
        argv += ["-n", "fake", "-m", "unused", "-s", "2", *extra]
        cpu = types.SimpleNamespace(is_available=lambda: False)
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(driver, "load_model", lambda *_: Descriptor()),
            mock.patch.object(driver.torch, "cuda", cpu),
            mock.patch.dict("os.environ", {"BATCH_SIZE": batch_size}),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            driver.main()

    def test_every_frame_is_written_byte_for_byte_as_before(self):
        for batch_size, threads in (("1", "1:1:1"), ("4", "3:3:3"), ("64", "2:2:8")):
            with self.subTest(batch_size=batch_size, threads=threads):
                self.run_driver("-j", threads, batch_size=batch_size)
                written = sorted(self.out.iterdir())
                self.assertEqual(len(written), FRAMES)
                for path in written:
                    want = expected_bytes(self.source / path.name)
                    self.assertEqual(path.read_bytes(), want, path.name)

    def test_tiled_output_has_every_frame(self):
        self.run_driver("-t", "28")
        self.assertEqual(len(list(self.out.iterdir())), FRAMES)

    def test_a_frame_that_cannot_be_saved_fails_the_run(self):
        self.out.mkdir()
        (self.out / "00007.jpg").mkdir()
        with self.assertRaises(OSError):
            self.run_driver()

    def test_an_unreadable_frame_fails_the_run(self):
        (self.source / "00005.jpg").write_bytes(b"not a picture")
        with self.assertRaises(OSError):
            self.run_driver()


if __name__ == "__main__":
    unittest.main()
