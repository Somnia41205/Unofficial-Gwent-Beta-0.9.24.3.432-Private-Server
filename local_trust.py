"""
The TLS certificate of a server, and what older launchers did with certificates.

Launchers up to v1.0.3 only talk to a server that calls itself GOG, so a server needs a
certificate for them. Every server makes its own (ensure_persistent_cert) and nothing has to trust
it: those launchers don't check it, newer ones don't use it.

Older Windows launchers installed certificates into LocalMachine\\Root, up to v1.0.3 even one whose
private key was public. ps_removal_snippet() removes them.

Requires the `cryptography` package (bundled by PyInstaller).
"""

import os
from datetime import datetime, timedelta, timezone

# Subject of the certs we make now, and of the released legacy cert. Nothing
# legitimate uses a gog.com name as a ROOT, so matching on it is safe.
SUBJECT_CN = "*.gog.com"
SUBJECT_ORG = "Gwent Beta Restoration (local only)"

# SHA-1 thumbprint of the legacy repo cert (its private key was public).
# Never reused, always removed.
LEGACY_THUMBPRINTS = (
    "C4C00A5E29304B961B176E6F5F2DBB0902319F75",
)

# Where older launchers kept their recovery script and a server's certificate.
SHARED_DIR = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                          "GwentBetaRestoration")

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


def ensure_persistent_cert(cert_dir, log_path=None, days=825, basename="fake"):
    """Reuse this machine's own pair if it is still good, otherwise make a new
    one. Files are <basename>.crt/.key, as server.py expects them.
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
    CurrentUser\\Root can raise an unsuppressable confirmation dialog)."""
    thumbs = ",".join(f"'{t}'" for t in LEGACY_THUMBPRINTS)
    # @(...) matters: deleting while the store is still being listed stops
    # after the first certificate.
    return (
        "@(Get-ChildItem Cert:\\LocalMachine\\Root | "
        f"Where-Object {{ $_.Subject -match '{_PS_SUBJECT_RE}' -or "
        f"@({thumbs}) -contains $_.Thumbprint }}) | Remove-Item -Force"
    )

