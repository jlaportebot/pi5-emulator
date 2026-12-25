"""Snapshots of stopped VMs, clone and the freed size."""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lobstervm import snapshots
from lobstervm.config import IMAGE, VmConfig, VmError, VmStore
from lobstervm.disk import image_info


@unittest.skipUnless(shutil.which("qemu-img"), "needs qemu-img")
class Snapshots(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        base = self.tmp / "base.img"
        base.write_bytes(bytes(1 << 20))
        env = patch.dict(os.environ, {"LOBSTER_BASE_DISK": str(base),
                                      "LOBSTERVM_RUNTIME": str(self.tmp / "run")})
        env.start()
        self.addCleanup(env.stop)
        self.store = VmStore(self.tmp / "home")
        self.store.create(VmConfig(name="a"))

    def test_take_list_restore_delete_while_stopped(self):
        snapshots.take(self.store, "a", "one")
        self.assertEqual(snapshots.tags(self.store, "a"), ["one"])
        self.assertFalse(snapshots.restore(self.store, "a", "one"))
        with self.assertRaisesRegex(VmError, "already"):
            snapshots.take(self.store, "a", "one")
        snapshots.delete(self.store, "a", "one")
        self.assertEqual(snapshots.tags(self.store, "a"), [])

    def test_image_vms_have_them_too(self):
        config = self.store.load("a")
        config.guest, config.base = IMAGE, "x.img"
        self.store.save(config)
        snapshots.take(self.store, "a", "one")
        self.assertEqual(snapshots.tags(self.store, "a"), ["one"])

    def test_bad_names_and_unknown_tags_are_refused(self):
        with self.assertRaises(VmError):
            snapshots.take(self.store, "a", "x y")
        with self.assertRaisesRegex(VmError, "no snapshot"):
            snapshots.restore(self.store, "a", "nope")

    def test_clone_copies_the_disk_and_keeps_the_original(self):
        snapshots.clone(self.store, "a", "b")
        self.assertEqual(self.store.load("b").name, "b")
        self.assertEqual(image_info(self.store.disk_path("b"))["virtual-size"], 1 << 20)
        self.assertTrue(self.store.exists("a"))
        self.assertGreater(snapshots.used_bytes(self.store.vm_dir("b")), 0)

    def test_a_failed_clone_leaves_nothing(self):
        with patch.object(snapshots, "_copy_disk", side_effect=VmError("full")), \
                self.assertRaises(VmError):
            snapshots.clone(self.store, "a", "b")
        self.assertFalse(self.store.vm_dir("b").exists())


if __name__ == "__main__":
    unittest.main()
