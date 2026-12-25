"""Run with the ROCm venv: venv/bin/python -m unittest test_convert_model (from this folder)."""

import os
import pickle
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import convert_model
import torch
from safetensors.torch import load_file
from spandrel import UnsupportedModelError
from spandrel.architectures.Compact.__arch.SRVGG import SRVGGNetCompact

SCRIPT = Path(convert_model.__file__).resolve()


class Exploit:
    """Unpickling this without weights_only would create the marker file."""

    def __init__(self, marker: Path):
        self.marker = marker

    def __reduce__(self):
        return (os.system, (f"touch {self.marker}",))


def tiny_state():
    torch.manual_seed(0)
    return SRVGGNetCompact(num_feat=8, num_conv=2, upscale=2).state_dict()


class ConvertTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.out = self.root / "out"
        self.out.mkdir()

    def checkpoint(self, content, name="tiny.pth") -> Path:
        path = self.root / name
        torch.save(content, path)
        return path

    def test_malicious_pickle_is_refused_and_runs_nothing(self):
        marker = self.root / "ran"
        source = self.checkpoint({"params": Exploit(marker)})
        with self.assertRaises(pickle.UnpicklingError):
            convert_model.convert(source, self.out)
        self.assertFalse(marker.exists())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_round_trip_keeps_tensors_and_reports_the_model(self):
        state = tiny_state()
        report = convert_model.convert(self.checkpoint({"params": state}), self.out)
        loaded = load_file(self.out / "tiny.safetensors")
        self.assertEqual(loaded.keys(), state.keys())
        for name, tensor in state.items():
            self.assertTrue(torch.equal(loaded[name], tensor), name)
        self.assertEqual(report["architecture"], "Compact")
        self.assertEqual(report["scale"], 2)
        self.assertEqual(report["input_channels"], 3)
        self.assertEqual(report["tensors_from"], "params")

    def test_prefers_params_ema_and_reports_dropped_entries(self):
        ema = tiny_state()
        other = {name: tensor + 1 for name, tensor in ema.items()}
        report = convert_model.convert(
            self.checkpoint({"params": other, "params_ema": {**ema, "note": "x"}}),
            self.out,
        )
        loaded = load_file(self.out / "tiny.safetensors")
        name = next(iter(ema))
        self.assertTrue(torch.equal(loaded[name], ema[name]))
        self.assertEqual(report["tensors_from"], "params_ema")
        self.assertEqual(report["dropped"], ["note"])

    def test_bare_state_dict_is_accepted(self):
        report = convert_model.convert(self.checkpoint(tiny_state()), self.out)
        self.assertEqual(report["tensors_from"], "root")

    def test_unknown_architecture_is_rejected_and_leaves_no_file(self):
        source = self.checkpoint({"params": {"weight": torch.zeros(2, 2)}})
        with self.assertRaises(UnsupportedModelError):
            convert_model.convert(source, self.out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_existing_output_is_not_overwritten(self):
        existing = self.out / "tiny.safetensors"
        existing.write_bytes(b"keep")
        with self.assertRaises(convert_model.Rejected):
            convert_model.convert(self.checkpoint(tiny_state()), self.out)
        self.assertEqual(existing.read_bytes(), b"keep")

    def test_command_line_converts_inside_the_sandbox(self):
        source = self.checkpoint({"params": tiny_state()})
        done = subprocess.run(
            [sys.executable, "-I", SCRIPT, source, self.out],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((self.out / "tiny.safetensors").is_file())

    def test_command_line_refuses_other_file_types(self):
        source = self.checkpoint(tiny_state(), name="tiny.ckpt")
        done = subprocess.run(
            [sys.executable, "-I", SCRIPT, source, self.out],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_sandbox_has_no_network_no_home_and_one_writable_folder(self):
        probe = """
import os, socket
def writable(path):
    try:
        open(path, "w").close()
        return True
    except OSError:
        return False
assert writable("/out/ok"), "output folder"
assert not writable("/in/model.pth"), "input"
assert os.listdir("/tmp") == [] and writable("/tmp/x"), "private tmp"
for path in ("/x", "/usr/x", os.path.join(os.sys.prefix, "x")):
    assert not writable(path), path
assert not os.path.exists(os.environ.get("HOME", "/home/nobody"))
assert set(os.environ) <= {"PWD", "LC_CTYPE"}, sorted(os.environ)
assert [name for _, name in socket.if_nameindex()] == ["lo"]
"""
        command = convert_model.sandbox_command(
            [sys.executable, "-I", "-c", probe],
            read_only={self.checkpoint(tiny_state()): "/in/model.pth"},
            writable=self.out,
        )
        done = subprocess.run(command, check=False, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
