"""Provision a dedicated two-party TLS identity without copying either private key.

Run "request" on the NAS. Transfer its public CSR to the Mac for "issue".
Return only ca.pem and owner.pem to the NAS. Rotate by pairing fresh directories.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

SERVER = "hakimi-agy-mac"
CLIENT = "hakimi-owner"
PEM = serialization.Encoding.PEM
HASH = hashes.SHA256()


def name(label):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])


def write(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)


def new_key(path):
    key = ec.generate_private_key(ec.SECP256R1())
    write(
        path,
        key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )
    return key


def request(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = new_key(directory / "owner.key")
    csr = x509.CertificateSigningRequestBuilder().subject_name(name(CLIENT)).sign(key, HASH)
    write(directory / "owner.csr", csr.public_bytes(PEM))


def issue(directory, csr_path):
    csr = x509.load_pem_x509_csr(csr_path.read_bytes())
    owner = csr.public_key()
    if (
        not csr.is_signature_valid
        or csr.subject != name(CLIENT)
        or not isinstance(owner, ec.EllipticCurvePublicKey)
        or not isinstance(owner.curve, ec.SECP256R1)
    ):
        raise ValueError("wrong owner request")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    mac = new_key(directory / "mac.key")
    # Only two leaf certificates; the ephemeral CA key is never serialized.
    ca = ec.generate_private_key(ec.SECP256R1())
    issuer = name("Hakimi AGY private pair")
    now = dt.datetime.now(dt.UTC)

    def sign(label, public, role=None):
        root = role is None
        builder = (
            x509.CertificateBuilder()
            .subject_name(name(label))
            .issuer_name(issuer)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(hours=1))
            .not_valid_after(now + dt.timedelta(days=1095))
            .public_key(public)
            .add_extension(x509.BasicConstraints(ca=root, path_length=0 if root else None), True)
            .add_extension(
                x509.KeyUsage(not root, False, False, False, False, root, root, False, False),
                True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), False
            )
        )
        if not root:
            builder = builder.add_extension(x509.ExtendedKeyUsage([role]), False)
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(label)]), False
            )
        return builder.sign(ca, HASH).public_bytes(PEM)

    write(directory / "ca.pem", sign("Hakimi AGY private pair", ca.public_key()))
    write(directory / "mac.pem", sign(SERVER, mac.public_key(), ExtendedKeyUsageOID.SERVER_AUTH))
    write(directory / "owner.pem", sign(CLIENT, owner, ExtendedKeyUsageOID.CLIENT_AUTH))


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["request", "issue"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--csr", type=Path)
    options = parser.parse_args()
    if options.action == "request":
        request(options.directory)
    elif options.csr:
        issue(options.directory, options.csr)
    else:
        parser.error("issue requires --csr")
