"""A stand-in for QEMU: its monitor, QMP and serial console, and a tiny guest.

The guest starts at a login prompt. Any name logs in; ``reboot`` and
``sudo poweroff`` end the process the way ``-no-reboot`` QEMU does.
"""
import json
import os
import socket
import sys
import threading
import time


FROZEN = ("[  195.1] systemd[1]: Failed to fork off sandboxing environment for executing "
          "generators: Protocol error\r\n[  196.0] systemd[1]: Freezing execution.\r\n")


def boot_output():
    """The login prompt, or a freeze for the first ``FAKE_FREEZE_BOOTS`` boots."""
    with open(os.environ["FAKE_QEMU_ARGV"]) as boots:
        number = len(boots.readlines())
    if number <= int(os.environ.get("FAKE_FREEZE_BOOTS", "0")):
        return "\r\n" + FROZEN
    return "\r\nraspberrypi login: "


def options(spec):
    return dict(part.split("=", 1) for part in spec.split(",")[1:] if "=" in part)


def listen(spec):
    values = options(spec)
    if "path" in values:
        server = socket.socket(socket.AF_UNIX)
        if os.path.exists(values["path"]):
            os.unlink(values["path"])
        server.bind(values["path"])
    else:
        server = socket.create_server(("127.0.0.1", int(values["port"])))
    server.listen()
    return server, values.get("logfile")


class Guest:
    def __init__(self):
        self.qmp, self.log, self.client, self.logged_in = None, None, None, False
        #: Like ``-S``: nothing runs until QMP says ``cont``.
        self.running = threading.Event()
        self.password_wanted = False
        self.password_of = None

    def show(self, text):
        data = text.encode()
        with open(self.log, "ab") as out:
            out.write(data)
        if self.client:
            try:
                self.client.sendall(data)
            except OSError:
                pass

    def end(self, reason):
        if self.qmp:
            event = {"event": "SHUTDOWN", "data": {"reason": reason}}
            self.qmp.sendall((json.dumps(event) + "\n").encode())
        os._exit(0)

    def sudo_gives_up(self):
        self.password_wanted = False
        self.show("\r\nsudo: timed out reading password\r\nann@raspberrypi:~ $ ")

    def zsh_login(self, text):
        """A login as ``login`` and Kali's zsh show it; no shell prompt we know."""
        if self.password_of is None:
            self.password_of = text
            self.show("\r\nPassword: ")
            return
        name, self.password_of = self.password_of, None
        if text != "secret":
            self.show("\r\n\r\nLogin incorrect\r\nraspberrypi login: ")
            return
        self.logged_in = True
        self.show(f"\r\nLinux kali 6.12\r\n({name})-[~]\r\n$ ")

    def line(self, text):
        self.running.wait()
        if text.endswith("sigkill"):
            os.kill(os.getpid(), 9)
        if text.endswith("kvmfail"):  # an error later on, that happens to say KVM
            print("kvm run failed: Bad address", file=sys.stderr, flush=True)
            os._exit(1)
        if text.endswith("crash"):
            os._exit(3)
        if text.endswith("breakboot"):
            # The guest broke its boot partition and reboots: the test swaps the card.
            os.replace(os.environ["FAKE_NEW_DISK"], self.disk)
            self.end("guest-reset")
        if text.endswith("reboot"):
            # What is typed now stays unread, so the console's connection is reset.
            time.sleep(float(os.environ.get("FAKE_SHUTDOWN_S", "0")))
            self.end("guest-reset")
        if self.password_wanted:
            self.password_wanted = False
            if text == "secret":
                self.end("guest-shutdown")
            self.show("\r\nSorry, try again.\r\n")
            return
        if text.endswith("freeze"):
            self.show("\r\n" + FROZEN)
            return
        if text.endswith("poweroff"):
            if os.environ.get("FAKE_SUDO_PASSWORD"):
                gone = os.environ.get("FAKE_SUDO_GONE")
                # "echo": the words of the prompt are on the screen, but a shell reads.
                self.password_wanted = gone != "echo"
                self.show("\r\n[sudo] password for ann: ")
                if gone == "timeout":
                    threading.Timer(0.7, self.sudo_gives_up).start()
                return
            self.end("guest-shutdown")
        if os.environ.get("FAKE_ZSH_LOGIN") and not self.logged_in and text:
            self.zsh_login(text)
            return
        self.logged_in = self.logged_in or bool(text)
        self.show("\r\nann@raspberrypi:~ $ " if self.logged_in else "\r\nraspberrypi login: ")


def serve(server, handle):
    def run():
        while True:
            client, _ = server.accept()
            try:
                handle(client)
            except OSError:
                pass
            client.close()

    threading.Thread(target=run, daemon=True).start()


#: What ``-M help`` and ``-M raspi5b,help`` of the fork answer.
MACHINE_HELP = "Supported machines are:\nraspi5b-2g  Pi 5\nraspi5b  Pi 5\n"
OPTION_HELP = ("raspi5b-machine options:\n  graphics=<bool>  - x\n"
               "  lobster-compat=<OnOffAuto> - x\n")


def main():
    if sys.argv[1:2] == ["-M"] and sys.argv[2].endswith("help"):
        print(MACHINE_HELP if sys.argv[2] == "help" else OPTION_HELP)
        return
    args, guest = sys.argv[1:], Guest()
    with open(os.environ["FAKE_QEMU_ARGV"], "a") as out:
        out.write(json.dumps(args) + "\n")
    refuses = os.environ.get("FAKE_KVM", "")
    with open(os.environ["FAKE_QEMU_ARGV"]) as boots:
        first = len(boots.readlines()) == 1
    if "kvm" in args and (refuses == "refuse" or refuses == "refuse-later" and not first):
        sys.exit("qemu-system-aarch64: -accel kvm: Could not access KVM kernel module: "
                 "Permission denied")
    chardevs = {}
    for flag, value in zip(args, args[1:]):
        if flag == "-drive":
            guest.disk = value.split("file=", 1)[1].split(",cache=")[0].replace(",,", ",")
        if flag == "-chardev":
            chardevs[options(value)["id"]] = value

    def serial(client):
        guest.client, typed = client, b""
        while data := client.recv(100):
            if not guest.password_wanted and guest.password_of is None \
                    and guest.running.is_set():
                guest.show(bytes(b for b in data if 32 <= b < 127).decode())  # tty echo
            if b"\x03" in data:  # Ctrl+C acts without Enter
                guest.password_wanted, data = False, data.replace(b"\x03", b"")
                guest.show("\r\nann@raspberrypi:~ $ ")
            typed += data
            while b"\r" in typed:
                line, typed = typed.split(b"\r", 1)
                guest.line(line.split(b"\x15")[-1].decode())  # ^U kills the line
        guest.client = None

    def monitor(client):
        client.sendall(b"(qemu) ")
        while data := client.recv(100):
            if b"quit" in data:
                guest.end("host-qmp-quit")
            client.sendall(data + b"VM status: running\r\n(qemu) ")

    def control(client):
        if os.environ.get("FAKE_QMP") == "drop":
            return  # the connection is closed at once, and QEMU runs on
        guest.qmp = client
        client.sendall(b'{"QMP": {}}\n')
        while data := client.recv(100):
            if b'"quit"' in data:
                guest.end("host-qmp-quit")
            if b'"cont"' in data:
                if os.environ.get("FAKE_KVM") == "killed":
                    os.kill(os.getpid(), 9)
                guest.show(boot_output())
                guest.running.set()
            client.sendall(b'{"return": {}}\n')

    with open(os.environ["FAKE_QEMU_ARGV"]) as boots:
        if len(boots.readlines()) > 1:  # a time with no QEMU to connect to
            time.sleep(float(os.environ.get("FAKE_REBOOT_GAP_S", "0")))
    server, guest.log = listen(chardevs["ser0"])
    if "-S" not in args:
        guest.running.set()
        guest.show(boot_output())
    serve(server, serial)
    if os.environ.get("FAKE_QMP") != "absent":
        serve(listen(chardevs["qmp0"])[0], control)
    serve(listen(chardevs["mon0"])[0], monitor)
    time.sleep(120)


if __name__ == "__main__":
    main()
