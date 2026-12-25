"""The New VM dialog's Create, on a computer with no tool on PATH."""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lobstervm import accel, gui
from lobstervm.config import VmStore

QEMU_IMG = shutil.which("qemu-img")


def variable(value):
    return SimpleNamespace(get=lambda: value)


@unittest.skipUnless(QEMU_IMG, "needs qemu-img")
class Create(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "base.img"
        self.base.write_bytes(bytes(1 << 20))
        self.store = VmStore(self.tmp / "home")

    def create(self, qemu_img):
        dialog = SimpleNamespace(
            store=self.store, name_var=variable("new"), memory_var=variable("4"),
            resolution_var=variable("1280x720"), accel_var=variable(accel.DEFAULT_ACCEL),
            top=SimpleNamespace(destroy=lambda: None), result=None)
        environment = {"PATH": "", "LOBSTER_QEMU_IMG": str(qemu_img),
                       "LOBSTER_BASE_DISK": str(self.base)}
        with patch.dict(os.environ, environment), \
                patch.object(gui.messagebox, "showerror") as error:
            gui.NewVmDialog._on_create(dialog)
        return dialog.result, error

    def test_create_uses_the_bundled_qemu_img(self):
        result, error = self.create(QEMU_IMG)
        error.assert_not_called()
        self.assertEqual(result, "new")
        self.assertTrue(self.store.disk_path("new").is_file())

    def test_a_failure_leaves_nothing(self):
        result, error = self.create(self.tmp / "no-such-qemu-img")
        error.assert_called_once()
        self.assertIsNone(result)
        self.assertFalse(self.store.vm_dir("new").exists())


if __name__ == "__main__":
    unittest.main()
