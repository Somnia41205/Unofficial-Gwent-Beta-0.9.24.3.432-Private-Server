"""
Locally generated TLS certs for the launchers and the server host.

WHY THIS EXISTS
---------------
Up to v1.0.3 every component used the repo's `Nginx/conf/fake.crt`, and the
Windows launcher installed it into LocalMachine\\Root once and never removed
it. That cert is CA:TRUE and its private key was public in the repo, so anyone
could mint certificates for ANY site that those PCs would silently trust.

Now no shared key exists anywhere. Every machine makes its own:

  * Windows launcher: a fresh key + cert per launcher session
    (generate_session_cert). The key is deleted from disk as soon as the local
    HTTPS proxy has loaded it, and the cert is only trusted while a game
    session runs (trust_cert / remove_our_certs).
  * Linux launcher: a persistent per-machine cert (ensure_persistent_cert),
    trusted only inside the launcher's own Wine prefix.
  * GwentServerHost: a persistent per-host cert for its nginx + server, which
    it publishes (public half only) to a locked ProgramData folder so the
    Windows launcher on the same PC can trust it during host-mode sessions.

Requires the `cryptography` package (bundled by PyInstaller).

Dev helper:  python local_trust.py --dev-cert Nginx/conf
    writes a fresh, gitignored fake.crt/fake.key pair for running from source.
"""

import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

_SW_HIDE = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW

# Subject of the certs we make now, and of the released legacy cert. Nothing
# legitimate uses a gog.com name as a ROOT, so matching on it is safe.
SUBJECT_CN = "*.gog.com"
SUBJECT_ORG = "Gwent Beta Restoration (local only)"

# SHA-1 thumbprint of the legacy repo cert (its private key was public).
# Never reused, always removed.
LEGACY_THUMBPRINTS = (
    "C4C00A5E29304B961B176E6F5F2DBB0902319F75",
)

# Admin-only folder shared by the launcher (crash-recovery script) and the
# server host (published host cert).
SHARED_DIR = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                          "GwentBetaRestoration")
HOST_CERT_PUBLISHED = os.path.join(SHARED_DIR, "host.crt")

# Names of every certificate a launcher version has installed.
INSTALLED_NAMES = ("*.gog.com", "seawolf-config.gog.com")

# PowerShell regex for the subject match. '*' and '.' escaped for -match.
# Certs from before June 2026 were named seawolf-config.gog.com.
_PS_SUBJECT_RE = r"CN=(\*|seawolf-config)\.gog\.com"


def _log(log_path, msg):
    if not log_path:
        return
    try:
        with open(log_path, "a") as f:
            f.write(f"[trust] {msg}\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Cert creation
# ---------------------------------------------------------------------------
def _make_cert(days):
    """Self-signed, CA:TRUE pathlen:0, SAN *.gog.com + gog.com, RSA 2048.
    Same shape as the old fake.crt (known to work with the game stack), plus
    pathlen:0 so even a stolen key couldn't mint an intermediate CA."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key()
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, SUBJECT_CN),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, SUBJECT_ORG),
    ])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))   # tolerate clock skew
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([
            x509.DNSName("*.gog.com"), x509.DNSName("gog.com")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(pub), critical=False)
        .sign(key, hashes.SHA256())
    )
    return cert, key


def _write_pair(cert, key, cert_path, key_path):
    from cryptography.hazmat.primitives import serialization
    os.makedirs(os.path.dirname(os.path.abspath(cert_path)), exist_ok=True)
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    if os.path.exists(key_path):
        os.remove(key_path)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))


def cert_fingerprint(cert_path):
    """Upper-case SHA-1 hex thumbprint (what Windows shows), or None."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        with open(cert_path, "rb") as f:
            c = x509.load_pem_x509_certificate(f.read())
        return c.fingerprint(hashes.SHA1()).hex().upper()
    except Exception:
        return None


def _usable(cert_path, key_path, min_days_left=30):
    """True if the pair exists, is ours (not the legacy public-key cert) and
    has at least min_days_left of validity."""
    if not (os.path.isfile(cert_path) and os.path.isfile(key_path)):
        return False
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        with open(cert_path, "rb") as f:
            c = x509.load_pem_x509_certificate(f.read())
        if cert_fingerprint(cert_path) in LEGACY_THUMBPRINTS:
            return False
        orgs = c.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
        if not orgs or orgs[0].value != SUBJECT_ORG:
            return False
        try:
            not_after = c.not_valid_after_utc
        except AttributeError:  # cryptography < 42
            not_after = c.not_valid_after.replace(tzinfo=timezone.utc)
        return not_after - datetime.now(timezone.utc) > timedelta(days=min_days_left)
    except Exception:
        return False


def generate_session_cert(out_dir, log_path=None):
    """Windows launcher: brand-new pair for this launcher session. The caller
    deletes the key once the proxy has loaded it. Returns (cert, key)."""
    cert, key = _make_cert(days=30)
    cert_path = os.path.join(out_dir, "session.crt")
    key_path = os.path.join(out_dir, "session.key")
    _write_pair(cert, key, cert_path, key_path)
    _log(log_path, f"generated session cert serial={cert.serial_number:x}")
    return cert_path, key_path


def ensure_persistent_cert(cert_dir, log_path=None, days=825, basename="fake"):
    """Linux launcher / server host: reuse this machine's own pair if it is
    still good, otherwise make a new one. Files are <basename>.crt/.key so
    existing configs (nginx, server.py's GWENT_CERT_DIR) keep working.
    Returns (cert_path, key_path, created)."""
    cert_path = os.path.join(cert_dir, basename + ".crt")
    key_path = os.path.join(cert_dir, basename + ".key")
    if _usable(cert_path, key_path):
        return cert_path, key_path, False
    cert, key = _make_cert(days=days)
    _write_pair(cert, key, cert_path, key_path)
    _log(log_path, f"generated persistent cert in {cert_dir} serial={cert.serial_number:x}")
    return cert_path, key_path, True


# ---------------------------------------------------------------------------
# Windows trust store
# ---------------------------------------------------------------------------
def ps_removal_snippet():
    """PowerShell that deletes every cert we ever installed from
    LocalMachine\\Root (the only store any launcher version wrote to; touching
    CurrentUser\\Root can raise an unsuppressable confirmation dialog).
    Shared by the live cleanup and the boot-time recovery script so the two
    can never drift apart."""
    thumbs = ",".join(f"'{t}'" for t in LEGACY_THUMBPRINTS)
    # @(...) matters: deleting while the store is still being listed stops
    # after the first certificate.
    return (
        "@(Get-ChildItem Cert:\\LocalMachine\\Root | "
        f"Where-Object {{ $_.Subject -match '{_PS_SUBJECT_RE}' -or "
        f"@({thumbs}) -contains $_.Thumbprint }}) | Remove-Item -Force"
    )


def remove_our_certs(log_path=None, extra_files=()):
    """Remove every cert this launcher (any version) put in the Root store.
    Idempotent. Also deletes stray cert copies older launchers left on disk."""
    if sys.platform != "win32":
        return
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             ps_removal_snippet()],
            capture_output=True, text=True, timeout=30, creationflags=_SW_HIDE)
        _log(log_path, f"remove certs (powershell) rc={r.returncode} {r.stderr.strip()[:200]}")
    except Exception as e:
        _log(log_path, f"remove certs (powershell) failed: {e}")
    # Fallback by thumbprint in case PowerShell is unavailable/locked down.
    for t in LEGACY_THUMBPRINTS:
        try:
            subprocess.run(["certutil", "-delstore", "root", t],
                           capture_output=True, timeout=15, creationflags=_SW_HIDE)
        except Exception:
            pass
    for p in extra_files:
        try:
            if p and os.path.isfile(p):
                os.remove(p)
                _log(log_path, f"deleted leftover {p}")
        except Exception:
            pass


def trust_cert(cert_path, log_path=None):
    """Add cert_path to LocalMachine\\Root for the duration of a session."""
    if sys.platform != "win32" or not cert_path or not os.path.isfile(cert_path):
        _log(log_path, f"trust skipped, cert not found: {cert_path}")
        return False
    try:
        r = subprocess.run(["certutil", "-addstore", "root", cert_path],
                           capture_output=True, text=True, timeout=30,
                           creationflags=_SW_HIDE)
        _log(log_path, f"trust {os.path.basename(cert_path)} certutil rc={r.returncode}")
        return r.returncode == 0
    except Exception as e:
        _log(log_path, f"trust failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Shared admin-only folder (Windows)
# ---------------------------------------------------------------------------
def lock_shared_dir():
    """SHARED_DIR: owner Administrators, SYSTEM + Administrators full control,
    Users read/execute, no inherited ACEs, so a standard user can't swap the
    recovery script or the published host cert."""
    if sys.platform != "win32":
        return
    os.makedirs(SHARED_DIR, exist_ok=True)
    subprocess.run(["icacls", SHARED_DIR, "/setowner", "*S-1-5-32-544", "/T", "/C", "/Q"],
                   capture_output=True, creationflags=_SW_HIDE)
    subprocess.run(["icacls", SHARED_DIR, "/inheritance:r",
                    "/grant:r", "*S-1-5-18:(OI)(CI)F",
                    "/grant:r", "*S-1-5-32-544:(OI)(CI)F",
                    "/grant:r", "*S-1-5-32-545:(OI)(CI)RX",
                    "/C", "/Q"],
                   capture_output=True, creationflags=_SW_HIDE)
    # Files take their access from the folder. Granting (OI)(CI) on the files
    # themselves (/T above) leaves them with no access for anyone.
    subprocess.run(["icacls", os.path.join(SHARED_DIR, "*"), "/reset", "/T", "/C", "/Q"],
                   capture_output=True, creationflags=_SW_HIDE)


def publish_host_cert(cert_path, log_path=None):
    """Server host: copy the PUBLIC cert to the shared folder, where the
    Windows launcher on this PC picks it up in host mode."""
    if sys.platform != "win32":
        return
    try:
        lock_shared_dir()
        shutil.copyfile(cert_path, HOST_CERT_PUBLISHED)
        lock_shared_dir()
        _log(log_path, f"published host cert -> {HOST_CERT_PUBLISHED}")
    except Exception as e:
        _log(log_path, f"publish host cert failed: {e}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--dev-cert":
        c, k, created = ensure_persistent_cert(sys.argv[2])
        print(("created " if created else "kept existing ") + c + " / " + k)
    else:
        print("usage: python local_trust.py --dev-cert <dir>")
