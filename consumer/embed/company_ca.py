"""Trust a company network's certificate, when the image was built with one.

A network that re-signs HTTPS needs its certificate trusted here before the search model
can download (issue 222). ``embeddington`` puts it in ``ca/`` once a person approves it.
The public certificates stay trusted, and nothing is ever left unchecked.
"""

import os
import ssl
from pathlib import Path


def trust(folder="ca", bundle="/tmp/company-ca-bundle.pem", env=os.environ, public=None):
    """Point ``SSL_CERT_FILE`` at the public certificates plus the ones in ``folder``.

    Call it before anything that downloads is imported.

    Args:
        folder: Where the ``*.pem`` files are.
        bundle: The file to write.
        env: The environment to change.
        public: The public certificates' file (default: the system's own).

    Returns:
        True when a certificate was added; False, with nothing changed, without one.
    """
    given = sorted(Path(folder).glob("*.pem"))
    if not given:
        return False
    public = public or ssl.get_default_verify_paths().cafile
    texts = [Path(path).read_text() for path in ([public] if public else []) + given]
    Path(bundle).write_text("\n".join(texts))
    env["SSL_CERT_FILE"] = str(bundle)
    return True
