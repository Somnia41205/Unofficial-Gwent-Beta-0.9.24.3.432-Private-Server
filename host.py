"""
The private server on this PC, for the launcher's "Host" page.

server.py, broker.py and relay.py run as processes of their own. The finished program has no
Python to start them with, so it starts itself once more with --role (see launcher.main). The
card data comes from the host's own game; nothing of it is shipped.
"""

import ctypes
import json
import os
import runpy
import socket
import subprocess
import sys
import time
import urllib.request

import game_setup
import local_trust

CODE = getattr(sys, "_MEIPASS", os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy"))
ROLES = ("server", "broker", "relay")
THIS_PC = "127.0.0.1"
PORTS = (7777, 8445, 8447, 8448)
OLD_LAUNCHERS_PORT = 443        # only for launchers up to v1.0.3; the rest works without it
FIREWALL_RULE = "Gwent Beta server"
_HIDE = 0x08000000   # CREATE_NO_WINDOW


def run_role(role, log):
    """What a process started with --role does."""
    sys.stdout = sys.stderr = open(log, "a", encoding="utf-8", buffering=1)
    sys.path.insert(0, CODE)
    script = os.path.join(CODE, role + ".py")
    sys.argv = [script]
    runpy.run_path(script, run_name="__main__")


def network_address():
    """This PC's address in the home network."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))      # sends nothing, but picks the network in use
            address = s.getsockname()[0]
        # With a VPN, that is the VPN's address.
        others = socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        return THIS_PC
    home = [a for a in (address, *others) if a.startswith("192.168.") and not a.endswith(".1")]
    return home[0] if home else address


def firewall_open():
    """None on Linux, where only the player knows."""
    if game_setup.in_wine():
        return None
    return subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", "name=" + FIREWALL_RULE],
                          capture_output=True, creationflags=_HIDE).returncode == 0


def open_firewall():
    """Let other PCs reach the server. Needs administrator rights."""
    ports = ",".join(map(str, sorted((*PORTS, OLD_LAUNCHERS_PORT))))
    r = subprocess.run(["netsh", "advfirewall", "firewall", "add", "rule", "name=" + FIREWALL_RULE, "dir=in",
                        "action=allow", "protocol=TCP", "localport=" + ports, "profile=any"],
                       capture_output=True, text=True, creationflags=_HIDE)
    if r.returncode:
        raise RuntimeError("Windows Firewall could not be changed: " + (r.stdout or r.stderr).strip())


def load_settings(data):
    try:
        with open(os.path.join(data, "settings.json"), encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_setting(data, name, value):
    """The server notices the change by itself, see server_setting() in server.py."""
    settings = {**load_settings(data), name: value}
    os.makedirs(data, exist_ok=True)
    with open(os.path.join(data, "settings.json"), "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)


class _Job:
    """Windows ends the processes in here as soon as the launcher is gone, also after a crash."""

    def __init__(self):
        from ctypes import wintypes as w
        self.k32 = k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = w.HANDLE
        k32.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
        k32.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        k32.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]

        class Limits(ctypes.Structure):     # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
            _fields_ = [("times", ctypes.c_int64 * 2), ("flags", w.DWORD), ("working_set", ctypes.c_size_t * 2),
                        ("active_processes", w.DWORD), ("affinity", ctypes.c_size_t), ("classes", w.DWORD * 2),
                        ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]
        limits = Limits(flags=0x2000)       # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        self.handle = k32.CreateJobObjectW(None, None)
        k32.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))

    def add(self, process):
        self.k32.AssignProcessToJobObject(self.handle, int(process._handle))

    def end_all(self):
        self.k32.TerminateJobObject(self.handle, 0)


class Server:
    def __init__(self):
        self.job = _Job()
        self.processes = {}
        self.log = None

    def start(self, gwent, data):
        """Returns once the server answers. Raises with a message for the player otherwise."""
        for port in PORTS:
            with socket.socket() as s:
                try:
                    s.bind(("0.0.0.0", port))
                except OSError:
                    raise RuntimeError("Another program uses port %d. Is a server running already?" % port) from None
        os.makedirs(data, exist_ok=True)
        self.log = os.path.join(data, "server.log")
        if os.path.exists(self.log):
            os.replace(self.log, self.log + ".old")
        self._copy_card_data(gwent, os.path.join(data, "Data_definitions"))
        certs = os.path.join(data, "certs")
        local_trust.ensure_persistent_cert(certs)
        env = dict(os.environ, GWENT_DATA_DIR=data, GWENT_USE_SQLITE="1", GWENT_SERVER_IP=network_address(),
                   GWENT_CERT_DIR=certs, GWENT_TLS_PORT=str(OLD_LAUNCHERS_PORT))
        me = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(sys.argv[0])]
        for role in ROLES:
            self.processes[role] = p = subprocess.Popen([*me, "--role", role, self.log], env=env, creationflags=_HIDE)
            self.job.add(p)
        deadline = time.monotonic() + 60
        while not self.answers():
            if self.ended() or time.monotonic() > deadline:
                self.stop()
                raise RuntimeError("The server did not start. The reason is in " + self.log)
            time.sleep(0.2)

    @staticmethod
    def _copy_card_data(gwent, folder):
        if CODE not in sys.path:
            sys.path.append(CODE)
        import extract_data_definitions
        os.makedirs(folder, exist_ok=True)
        try:
            extract_data_definitions.run_extraction(gwent, folder)
        except SystemExit:
            raise RuntimeError("The card data could not be read from " + gwent) from None

    @staticmethod
    def answers():
        try:
            urllib.request.urlopen(f"http://{THIS_PC}:8448/settings", timeout=2).read()
            for port in PORTS:
                socket.create_connection((THIS_PC, port), 2).close()
            return True
        except OSError:
            return False

    @property
    def running(self):
        return bool(self.processes)

    def ended(self):
        """The part that ended by itself, if any."""
        return next((role for role, p in self.processes.items() if p.poll() is not None), None)

    def stop(self):
        self.job.end_all()
        for p in self.processes.values():
            p.kill()        # in case it isn't in the job
            p.wait(10)
        self.processes = {}
