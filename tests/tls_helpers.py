import os
import shutil
import subprocess
import unittest
from pathlib import Path


def create_test_certificate(directory):
    openssl = shutil.which("openssl")
    if openssl is None and os.name == "nt":
        openssl_candidates = (
            Path(os.environ.get("ProgramFiles", "C:\\Program Files"))
            / "Git"
            / "usr"
            / "bin"
            / "openssl.exe",
            Path(os.environ.get("ProgramFiles", "C:\\Program Files"))
            / "OpenSSL-Win64"
            / "bin"
            / "openssl.exe",
        )
        openssl = next(
            (str(candidate) for candidate in openssl_candidates if candidate.is_file()),
            None,
        )
    if openssl is None:
        raise unittest.SkipTest("OpenSSL is required to generate temporary TLS test certificates.")

    directory = Path(directory)
    certificate = directory / "server.crt"
    private_key = directory / "server.key"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(private_key),
            "-out",
            str(certificate),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return certificate, private_key
