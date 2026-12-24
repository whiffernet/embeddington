"""The certificate a company network signs HTTPS with: find it, name it, save it.

Some networks open HTTPS traffic and sign it again with a certificate authority of their
own. The computer trusts that authority; the container that runs the search model doesn't,
so the model can't download (EMB-36, issue 222). This module finds that authority among
the certificates an administrator put on this computer, and saves it where the embed
image copies it from (``consumer/embed/ca/``, which git ignores).

Only the authority that really signs this network's traffic is ever offered: each one
found is tried alone against `HOST`. Certificate checks are never turned off.
"""

import re
import socket
import ssl
import subprocess
from dataclasses import dataclass
from pathlib import Path

from installer.errors import SetupError, anchor

HOST = "huggingface.co"  # where the model comes from
KEYCHAIN = "/Library/Keychains/System.keychain"
# Where an administrator adds certificates: Debian and Ubuntu, Fedora and Red Hat, Arch.
LINUX_FOLDERS = (
    Path("/usr/local/share/ca-certificates"),
    Path("/etc/pki/ca-trust/source/anchors"),
    Path("/etc/ca-certificates/trust-source/anchors"),
)
CONNECT_SECONDS = 10

_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL)


@dataclass(frozen=True)
class Authority:
    """One certificate authority.

    Attributes:
        name: Its common name, or its organizational unit when it has none.
        organization: Its organization, or "".
        expires: When it expires, as the certificate says it.
        sha256: Its SHA-256 fingerprint, as pairs joined by colons.
        pem: The certificate itself.
    """

    name: str
    organization: str
    expires: str
    sha256: str
    pem: str


def _connect(host):
    return socket.create_connection((host, 443), timeout=CONNECT_SECONDS)


def _signs(pems):
    """Whether these authorities, and nothing else, vouch for what `HOST` answers here.

    Raises:
        OSError: When `HOST` couldn't be reached at all.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    for pem in pems:
        context.load_verify_locations(cadata=pem)
    with _connect(HOST) as plain:
        try:
            with context.wrap_socket(plain, server_hostname=HOST):
                return True
        except ssl.SSLCertVerificationError:
            return False


def _read(pem):
    """The `Authority` in one PEM block, or None when it isn't a usable authority."""
    import hashlib

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.load_verify_locations(cadata=pem)
        der = ssl.PEM_cert_to_DER_cert(pem)
    except (ssl.SSLError, ValueError):
        return None
    listed = context.get_ca_certs()  # only authorities are listed
    if not listed:
        return None
    subject = dict(pair for part in listed[0].get("subject", ()) for pair in part)
    digest = hashlib.sha256(der).hexdigest().upper()
    return Authority(
        name=subject.get("commonName") or subject.get("organizationalUnitName") or "(no name)",
        organization=subject.get("organizationName", ""),
        expires=listed[0].get("notAfter", "unknown"),
        sha256=":".join(digest[i : i + 2] for i in range(0, len(digest), 2)),
        pem=pem + "\n",
    )


def _authorities(texts):
    """Each different authority in these PEM texts, in order."""
    found = {}
    for text in texts:
        for pem in _BLOCK.findall(text):
            authority = _read(pem)
            if authority is not None:
                found.setdefault(authority.sha256, authority)
    return list(found.values())


def _texts(run, platform):
    """What an administrator added to this computer, as PEM texts."""
    if platform == "darwin":
        try:
            listed = run(["security", "find-certificate", "-a", "-p", KEYCHAIN])
        except (OSError, subprocess.SubprocessError):
            return []
        return [listed.out] if listed.rc == 0 else []
    texts = []
    for folder in LINUX_FOLDERS:
        for path in sorted(folder.rglob("*")):
            try:
                texts.append(path.read_text())
            except (OSError, UnicodeDecodeError):
                continue
    return texts


def _error(friendly, fix):
    return SetupError("EMB-37", friendly, fix)


def find(run, platform, file=None):
    """Find the authority that signs this network's HTTPS traffic.

    Args:
        run: runner.run-compatible callable.
        platform: "darwin", "linux" or "wsl2".
        file: A PEM file to look in instead of this computer's own certificates.

    Returns:
        The `Authority`.

    Raises:
        SetupError: EMB-37 when the file can't be read, `HOST` can't be reached, or none
            of the certificates found signs this network's traffic.
    """
    if file is not None:
        try:
            texts = [Path(file).expanduser().read_text()]
        except (OSError, UnicodeDecodeError) as exc:
            raise _error(
                f"Couldn't read a certificate from {file}: {type(exc).__name__}.",
                "Give the path of a PEM file: text that starts with BEGIN CERTIFICATE.",
            ) from exc
    else:
        texts = _texts(run, platform)
    authorities = _authorities(texts)
    try:
        for authority in authorities:
            if _signs([authority.pem]):
                return authority
    except OSError as exc:
        raise _error(
            f"Couldn't reach {HOST} to see which certificate this network uses "
            f"({type(exc).__name__}).",
            "Check your connection, then try again.",
        ) from exc
    where = f"in {file}" if file is not None else "added to this computer"
    raise _error(
        f"None of the certificates {where} is the one this network signs secure traffic with.",
        "Ask your IT team for the network's root certificate as a PEM file, then run: "
        "embeddington propose company-certificate file=/path/to/it.pem "
        f"({anchor('EMB-37')})",
    )


def _path(repo_root):
    return Path(repo_root) / "consumer" / "embed" / "ca" / "company.pem"


def saved(repo_root):
    """The certificate saved for the search model's container, or None.

    Args:
        repo_root: The clone root.

    Returns:
        Its PEM text, or None when there is none.
    """
    try:
        return _path(repo_root).read_text()
    except (OSError, UnicodeDecodeError):
        return None


def still_fits(pem):
    """Whether a saved certificate can still be the one this network signs with.

    Args:
        pem: A PEM certificate.

    Returns:
        False when the network proved otherwise, or when it isn't a certificate. True when
        it signs this network's traffic, and when the network couldn't be reached to ask.
    """
    if not _authorities([pem]):
        return False
    try:
        return _signs([pem])
    except OSError:
        return True


def save(repo_root, authority):
    """Save an authority where the embed image copies it from, replacing an earlier one.

    Args:
        repo_root: The clone root.
        authority: The `Authority`.

    Raises:
        OSError: When it couldn't be written.
    """
    path = _path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(authority.pem)
    partial.replace(path)
