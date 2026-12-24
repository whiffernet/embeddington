"""A stand-in for a network that re-signs HTTPS, for the company certificate tests.

A throwaway authority signs a certificate for ``huggingface.co``, and a TLS server on a
loopback port answers with it, as an inspecting network would. Everything is made with the
``openssl`` command while the tests run, so no key or certificate is kept in the repo.
"""

import contextlib
import shutil
import socket
import ssl
import subprocess
import threading

import pytest

HOST = "huggingface.co"


def _openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=30)


def make_authority(folder, name, organization="Example Corp"):
    """Make a certificate authority in ``folder``.

    Args:
        folder: Where its files go.
        name: Its common name, also used for the file names.
        organization: Its organization name.

    Returns:
        ``(certificate path, key path)``.
    """
    if shutil.which("openssl") is None:
        pytest.skip("needs the openssl command")
    cert, key = folder / f"{name}.pem", folder / f"{name}.key"
    _openssl(
        "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
        "-days", "30", "-subj", f"/O={organization}/CN={name}", "-keyout", str(key),
        "-out", str(cert), "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    )  # fmt: skip
    return cert, key


@contextlib.contextmanager
def signed_by(folder, authority):
    """Serve TLS as `HOST` with a certificate ``authority`` signed.

    Args:
        folder: Where the server's files go.
        authority: What `make_authority` returned.

    Yields:
        A callable(host) that connects to the server whatever the host.
    """
    cert, key = authority
    leaf, leaf_key, request = folder / "leaf.pem", folder / "leaf.key", folder / "leaf.csr"
    names = folder / "names.txt"
    names.write_text(f"subjectAltName=DNS:{HOST}\n")
    _openssl(
        "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
        "-subj", f"/CN={HOST}", "-keyout", str(leaf_key), "-out", str(request),
    )  # fmt: skip
    _openssl(
        "x509", "-req", "-in", str(request), "-CA", str(cert), "-CAkey", str(key),
        "-CAcreateserial", "-days", "30", "-extfile", str(names), "-out", str(leaf),
    )  # fmt: skip
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(leaf, leaf_key)
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            with contextlib.suppress(OSError), client:
                client.settimeout(5)
                with context.wrap_socket(client, server_side=True) as tls:
                    tls.recv(1)

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield lambda _host: socket.create_connection(listener.getsockname(), timeout=5)
    finally:
        listener.close()
