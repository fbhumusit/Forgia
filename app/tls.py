# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""A private certificate authority for installations without a public certificate (FORGIA_CERT_RESOLVER=self).

Forgia creates once a CA that is *name-constrained* to its own domain: even a stolen CA key could only
vouch for <domain> and its subdomains, never for other sites. It then issues one certificate for
<domain> and *.<domain>, hands it to Traefik as its default certificate (file provider) and renews it
well before it expires. Installing ca.crt on a PC or phone removes the browser warning there."""
import asyncio
import datetime as dt
import logging
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .config import settings

log = logging.getLogger("forgia")
LEAF_DAYS = 825        # the longest browsers and phones accept for a private certificate
RENEW_BEFORE = 60      # days
CA_YEARS = 10


def tls_dir() -> Path:
    return Path(settings.data_dir) / "tls"


def traefik_dir() -> Path:
    return tls_dir() / "traefik"   # mounted read-only in Traefik at /tls/traefik


def enabled() -> bool:
    return settings.cert_resolver == "self" and bool(settings.base_domain)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _write(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.chmod(mode)
    tmp.replace(path)


def _ca(domain: str) -> tuple:
    d = tls_dir()
    key_p, crt_p = d / "ca.key", d / "ca.crt"
    if key_p.exists() and crt_p.exists():
        key = serialization.load_pem_private_key(key_p.read_bytes(), None)
        crt = x509.load_pem_x509_certificate(crt_p.read_bytes())
        try:
            nc = crt.extensions.get_extension_for_class(x509.NameConstraints).value
            if [n.value for n in nc.permitted_subtrees] == [domain]:
                return key, crt
        except x509.ExtensionNotFound:
            pass
        log.info("tls: the domain changed, creating a new authority for %s", domain)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Forgia"),
                      x509.NameAttribute(NameOID.COMMON_NAME, f"Forgia CA {domain}")])
    now = _now()
    crt = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
           .serial_number(x509.random_serial_number())
           .not_valid_before(now - dt.timedelta(minutes=5))
           .not_valid_after(now + dt.timedelta(days=365 * CA_YEARS))
           .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
           .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                        content_commitment=False, key_encipherment=False, data_encipherment=False,
                                        key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
           .add_extension(x509.NameConstraints(permitted_subtrees=[x509.DNSName(domain)], excluded_subtrees=None),
                          critical=True)
           .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
           .sign(key, hashes.SHA256()))
    _write(key_p, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()), 0o600)
    _write(crt_p, crt.public_bytes(serialization.Encoding.PEM), 0o644)
    for old in ("server.crt", "server.key"):  # issued by the previous CA
        (traefik_dir() / old).unlink(missing_ok=True)
    return key, crt


def _leaf_ok(path: Path, domain: str, ca) -> bool:
    if not path.exists():
        return False
    crt = x509.load_pem_x509_certificate(path.read_bytes())
    try:
        sans = crt.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:
        return False
    return (crt.issuer == ca.subject and set(sans) == {domain, f"*.{domain}"}
            and crt.not_valid_after_utc - _now() > dt.timedelta(days=RENEW_BEFORE))


def ensure() -> dict:
    """Create or renew what is missing. Returns a short status."""
    if not enabled():
        return {"enabled": False}
    domain = settings.base_domain
    traefik_dir().mkdir(parents=True, exist_ok=True)
    tls_dir().chmod(0o755)
    ca_key, ca = _ca(domain)
    crt_p, key_p = traefik_dir() / "server.crt", traefik_dir() / "server.key"
    if not _leaf_ok(crt_p, domain, ca):
        key = ec.generate_private_key(ec.SECP256R1())
        now = _now()
        crt = (x509.CertificateBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"*.{domain}")]))
               .issuer_name(ca.subject).public_key(key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=LEAF_DAYS))
               .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain), x509.DNSName(f"*.{domain}")]),
                              critical=False)
               .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
               .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), critical=False)
               .sign(ca_key, hashes.SHA256()))
        _write(key_p, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()), 0o600)
        _write(crt_p, crt.public_bytes(serialization.Encoding.PEM), 0o644)
        log.info("tls: new certificate for *.%s, valid until %s", domain, crt.not_valid_after_utc.date())
    dyn = ("# scritto da Forgia: certificato firmato dall'autorita' privata di Forgia\n"
           "tls:\n  stores:\n    default:\n      defaultCertificate:\n"
           "        certFile: /tls/traefik/server.crt\n        keyFile: /tls/traefik/server.key\n")
    if not (traefik_dir() / "dynamic.yml").exists() or (traefik_dir() / "dynamic.yml").read_text() != dyn:
        _write(traefik_dir() / "dynamic.yml", dyn.encode(), 0o644)
    leaf = x509.load_pem_x509_certificate(crt_p.read_bytes())
    return {"enabled": True, "domain": domain, "ca_until": ca.not_valid_after_utc.isoformat(),
            "cert_until": leaf.not_valid_after_utc.isoformat(),
            "ca_fingerprint": ca.fingerprint(hashes.SHA256()).hex(":").upper()}


def ca_pem() -> bytes | None:
    p = tls_dir() / "ca.crt"
    return p.read_bytes() if enabled() and p.exists() else None


async def renewer() -> None:
    while True:
        try:
            await asyncio.to_thread(ensure)
        except Exception:  # noqa: BLE001
            log.exception("tls: certificate renewal failed")
        await asyncio.sleep(12 * 3600)
