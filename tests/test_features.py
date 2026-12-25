"""The list of features a release needs from QEMU."""
import unittest
from unittest.mock import patch

from lobstervm import features
from lobstervm.config import VmError

MACHINES = "raspi5b  x\nraspi5b-2g  x\n"


def answers(options, machines=MACHINES):
    return lambda qemu, *args: machines if args == ("-M", "help") else options


class Features(unittest.TestCase):
    def test_old_qemu_runs_lobsteros_but_no_images(self):
        with patch.object(features, "_ask", answers("  graphics=<bool> - x\n")):
            features.require_features("q", (features.LOBSTER,))
            with self.assertRaisesRegex(VmError, "lobster-compat"):
                features.require_features("q", (features.IMAGE,))

    def test_a_qemu_without_the_board_is_refused(self):
        with patch.object(features, "_ask", answers("", machines="virt  x\n")):
            self.assertIn("machine raspi5b", features.missing_features("q"))

    def test_a_program_that_cannot_run_is_a_clear_error(self):
        with self.assertRaisesRegex(VmError, "cannot run"):
            features.missing_features("/nonexistent/qemu")


if __name__ == "__main__":
    unittest.main()
