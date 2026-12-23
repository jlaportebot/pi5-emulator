"""PyInstaller entry point of the windowed executable (``LobsterVM``)."""
import sys

from lobstervm import supervise
from lobstervm.gui import main

if __name__ == "__main__":
    # A frozen build starts an image VM's supervisor through its own executable.
    if sys.argv[1:2] == ["_supervise"]:
        sys.exit(supervise.main(sys.argv[2:]))
    sys.exit(main())
