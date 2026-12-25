"""
What the launcher changes on the PC, and nothing else:

  * files in the game folder: MelonLoader, the mod, two settings files, the data of the Midwinter Hunt
  * the Visual C++ runtime MelonLoader needs, if it is missing
  * on Linux, one entry in the settings of Wine or Proton, so that they load MelonLoader
  * removal of what launchers up to v1.0.3 left behind (they redirected the
    PC's DNS, installed certificates and swapped GOG Galaxy's service)

todo() finds out what is needed without changing anything. run() does it. If
that needs administrator rights, the launcher starts itself once more with
--setup and those rights; playing never needs them.
"""

import hashlib
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

import certifi

import local_trust

BUNDLE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
_HIDE = 0x08000000   # CREATE_NO_WINDOW

MELONLOADER_URL = "https://github.com/LavaGang/MelonLoader/releases/download/v0.5.7/MelonLoader.x64.zip"
VCREDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"

# source next to this file -> place in the game folder
GAME_FILES = {
    "GwentBetaRestorationMod.dll": os.path.join("Mods", "GwentBetaRestorationMod.dll"),
    os.path.join("settings", "config.json"): os.path.join("Gwent_Data", "StreamingAssets", "Settings", "config.json"),
    os.path.join("settings", "Launch.cfg"): os.path.join("Gwent_Data", "StreamingAssets", "Settings", "Launch.cfg"),
    # from 0.9.18; the last beta came out after the event and no longer has it
    os.path.join("events", "holidayevents"): os.path.join("Gwent_Data", "StreamingAssets", "AssetBundles", "holidayevents"),
}
# The game and MelonLoader write here while playing (logs, the player's choices).
WRITABLE_FOLDERS = ("MelonLoader", "UserData")

# Left behind by older launchers
SERVICE_NAME = "GalaxyCommunication"
SERVICE_EXE = r"C:\ProgramData\GOG.com\Galaxy\redists\GalaxyCommunication.exe"
SERVICE_BACKUP = SERVICE_EXE + ".gog_backup"
STAND_IN_SHA256 = "d0bab5bf442b233d31feeed1b4d305a2366ab14d530853d5f0ad035d4652adc4"
RUNONCE_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce"
RUNONCE_NAME = "GwentBetaDnsRestore"


# MelonLoader comes into the game as version.dll. Wine takes its own unless told otherwise.
WINE_KEY, WINE_DLL, WINE_ORDER = r"Software\Wine\DllOverrides", "version", "native,builtin"


def in_wine():
    """Whether this runs on Linux, in Wine or Proton."""
    import ctypes
    return hasattr(ctypes.windll.ntdll, "wine_get_version")


def _wine_prepared():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINE_KEY) as key:
            return winreg.QueryValueEx(key, WINE_DLL)[0] == WINE_ORDER
    except OSError:
        return False


def _prepare_wine():
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, WINE_KEY) as key:
        winreg.SetValueEx(key, WINE_DLL, 0, winreg.REG_SZ, WINE_ORDER)


def validate_gwent_install(path):
    return (os.path.isfile(os.path.join(path, "Gwent.exe")) and
            os.path.isfile(os.path.join(path, "Gwent_Data", "Managed", "Assembly-CSharp.dll")))


def _sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _same(a, b):
    return os.path.isfile(b) and os.path.getsize(a) == os.path.getsize(b) and _sha256(a) == _sha256(b)


# ---------------------------------------------------------------------------
# Finding out what is needed (changes nothing)
# ---------------------------------------------------------------------------
def outdated_files(gwent):
    return [(src, os.path.join(gwent, dst))
            for src, dst in ((os.path.join(BUNDLE_DIR, s), d) for s, d in GAME_FILES.items())
            if not _same(src, os.path.join(gwent, dst))]


def melonloader_missing(gwent):
    return not (os.path.isdir(os.path.join(gwent, "MelonLoader")) and
                os.path.isfile(os.path.join(gwent, "version.dll")))


def vcredist_missing():
    if in_wine():
        return False    # has its own
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    return not all(os.path.isfile(os.path.join(system32, f)) for f in ("MSVCP140.dll", "VCRUNTIME140.dll"))


def is_writable(folder):
    """Whether this user can create files in folder (or in its parent, if it doesn't exist)."""
    while not os.path.isdir(folder):
        folder = os.path.dirname(folder)
    # Not with tempfile: on Windows it retries for ages in a read-only folder.
    probe = os.path.join(folder, "gwent-write-test-%d" % os.getpid())
    try:
        open(probe, "x").close()
    except OSError:
        return False
    os.remove(probe)
    return True


def _old_certs():
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    found = []
    for der, encoding, _trust in ssl.enum_certificates("ROOT"):
        if encoding != "x509_asn" or b".gog.com" not in der:
            continue
        names = x509.load_der_x509_certificate(der).subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if names and names[0].value in local_trust.INSTALLED_NAMES:
            found.append(names[0].value)
    return found


def _recovery_armed():
    """An old launcher was killed before it could restore the PC's DNS settings."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RUNONCE_KEY) as key:
            winreg.QueryValueEx(key, RUNONCE_NAME)
        return True
    except OSError:
        return os.path.exists(os.path.join(local_trust.SHARED_DIR, "recover.ps1"))


def _stand_in_installed():
    return os.path.isfile(SERVICE_EXE) and _sha256(SERVICE_EXE) == STAND_IN_SHA256


def leftovers():
    found = []
    if _old_certs():
        found.append("certificates")
    if os.path.isfile(SERVICE_BACKUP) or _stand_in_installed():
        found.append("GOG Galaxy service")
    if _recovery_armed():
        found.append("network settings")
    elif os.path.exists(os.path.join(local_trust.SHARED_DIR, "host.crt")):
        found.append("a certificate file")
    return found


def todo(gwent):
    """(what has to be done, whether it needs administrator rights)"""
    steps, admin = [], False
    if vcredist_missing():
        steps.append("install the Visual C++ runtime")
        admin = True
    if melonloader_missing(gwent):
        steps.append("install MelonLoader")
        admin |= not is_writable(gwent)
    if outdated_files(gwent):
        steps.append("install the mod")
        admin |= not all(is_writable(os.path.dirname(dst)) for _src, dst in outdated_files(gwent))
    if not all(is_writable(os.path.join(gwent, f)) for f in WRITABLE_FOLDERS):
        steps.append("let the game save its settings")
        admin = True
    if in_wine() and not _wine_prepared():
        steps.append("prepare Wine for MelonLoader")
    old = leftovers()
    if old:
        steps.append("remove what the old launcher left behind (%s)" % ", ".join(old))
        admin = True
    return steps, admin


# ---------------------------------------------------------------------------
# Doing it
# ---------------------------------------------------------------------------
def open_url(url, timeout):
    """The site's certificate is verified. Windows fetches the certificates of the authorities only
    when its own programs need them, so a fresh PC may not know GitHub's; that's what certifi is for."""
    context = ssl.create_default_context()
    context.load_verify_locations(certifi.where())
    return urllib.request.urlopen(url, timeout=timeout, context=context)


def download_file(url, dest, progress=None):
    with open_url(url, timeout=60) as resp, open(dest, "wb") as f:
        total, done = int(resp.headers.get("Content-Length", 0)), 0
        for chunk in iter(lambda: resp.read(256 * 1024), b""):
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)


def _run(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60, creationflags=_HIDE)


def _powershell(command):
    return _run("powershell", "-NoProfile", "-NonInteractive", "-Command", command)


def _install(gwent, status, progress):
    with tempfile.TemporaryDirectory() as tmp:
        if vcredist_missing():
            status("Installing the Visual C++ runtime...")
            exe = os.path.join(tmp, "vc_redist.x64.exe")
            download_file(VCREDIST_URL, exe, progress)
            code = subprocess.run([exe, "/install", "/quiet", "/norestart"]).returncode
            if code not in (0, 3010, 1638):   # done, done but reboot, newer one present
                raise RuntimeError("The Visual C++ runtime could not be installed (code %d)." % code)
        if melonloader_missing(gwent):
            status("Installing MelonLoader...")
            archive = os.path.join(tmp, "MelonLoader.zip")
            download_file(MELONLOADER_URL, archive, progress)
            with zipfile.ZipFile(archive) as z:
                z.extractall(gwent)
    for src, dst in outdated_files(gwent):
        status("Installing the mod...")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)


def _allow_saving(gwent):
    """Give players write access to WRITABLE_FOLDERS. Needs administrator rights."""
    for name in WRITABLE_FOLDERS:
        folder = os.path.join(gwent, name)
        os.makedirs(folder, exist_ok=True)
        # Users: modify, for this folder and (by inheritance) everything in it.
        r = _run("icacls", folder, "/grant", "*S-1-5-32-545:(OI)(CI)M", "/Q")
        if r.returncode:
            raise RuntimeError("Could not make %s writable: %s" % (folder, (r.stderr or r.stdout).strip()))


def _restore_service():
    if not (os.path.isfile(SERVICE_BACKUP) or _stand_in_installed()):
        return
    _run("sc", "stop", SERVICE_NAME)
    _run("taskkill", "/F", "/IM", "GalaxyCommunication.exe")
    if os.path.isfile(SERVICE_BACKUP):
        os.replace(SERVICE_BACKUP, SERVICE_EXE)
    else:
        # GOG Galaxy was never installed: the old launcher made the service itself.
        _run("sc", "delete", SERVICE_NAME)
        os.remove(SERVICE_EXE)


def _restore_network():
    if not _recovery_armed():
        return
    # Only adapters that still point at the old launcher's DNS proxy.
    _powershell(
        "Get-DnsClientServerAddress -AddressFamily IPv4 | "
        "Where-Object { $_.ServerAddresses -contains '127.0.0.1' } | ForEach-Object { "
        "Set-DnsClientServerAddress -InterfaceIndex $_.InterfaceIndex -ResetServerAddresses; "
        "Set-NetAdapterBinding -Name $_.InterfaceAlias -ComponentID ms_tcpip6 -Enabled $true }; "
        "Start-Service Dnscache; Clear-DnsClientCache")
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RUNONCE_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUNONCE_NAME)
    except FileNotFoundError:
        pass


def _clean_up():
    if _old_certs():
        _powershell(local_trust.ps_removal_snippet())
    _restore_service()
    _restore_network()
    # Some versions left these files without any access rights.
    _run("icacls", os.path.join(local_trust.SHARED_DIR, "*"), "/reset", "/C", "/Q")
    for name in ("recover.ps1", "host.crt"):
        path = os.path.join(local_trust.SHARED_DIR, name)
        if os.path.exists(path):
            os.remove(path)
    if os.path.isdir(local_trust.SHARED_DIR) and not os.listdir(local_trust.SHARED_DIR):
        os.rmdir(local_trust.SHARED_DIR)


def run(gwent, status=lambda text: None, progress=None):
    """Do everything todo() lists, except _allow_saving(), which only makes sense
    in set_up(). Raises if the game would not work afterwards."""
    _install(gwent, status, progress)
    if in_wine() and not _wine_prepared():
        _prepare_wine()
    if leftovers():
        status("Removing what the old launcher left behind...")
        _clean_up()


def run_as_admin(*args):
    """Run this program again as administrator with these arguments and wait for it. It has to
    report with report_to(). Raises with a message for the player if it did not work."""
    import ctypes
    from ctypes import wintypes

    class Info(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
                    ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
                    ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                    ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
                    ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]

    fd, result = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    args = [*args, result]
    if not getattr(sys, "frozen", False):
        args.insert(0, os.path.abspath(sys.argv[0]))
    info = Info(cbSize=ctypes.sizeof(Info), fMask=0x40, lpVerb="runas", lpFile=sys.executable,   # 0x40: keep hProcess
                lpParameters=subprocess.list2cmdline(args), nShow=0)
    try:
        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
            raise RuntimeError("This needs your permission once. Press the button again and choose Yes.")
        ctypes.windll.kernel32.WaitForSingleObject(wintypes.HANDLE(info.hProcess), 0xFFFFFFFF)
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(info.hProcess))
        with open(result, encoding="utf-8") as f:
            text = f.read()
        if not text:
            raise RuntimeError("Setup stopped before it was finished.")
        error = json.loads(text)["error"]
        if error:
            raise RuntimeError(error)
    finally:
        os.remove(result)


def set_up(gwent):
    """The part that needs administrator rights. Entry point of the --setup process."""
    if not validate_gwent_install(gwent):
        raise RuntimeError("Not a Gwent folder: " + gwent)
    run(gwent)
    # Always: with administrator rights, is_writable() can't tell whether the
    # player could write there.
    _allow_saving(gwent)


def report_to(result, function, *args):
    """Call function(*args) and tell the process that waits in run_as_admin() how it went."""
    error = None
    try:
        function(*args)
    except Exception as e:
        error = str(e) or repr(e)
    with open(result, "w", encoding="utf-8") as f:
        json.dump({"error": error}, f)
