import os
import ssl


MINIMUM_TLS_VERSION = ssl.TLSVersion.TLSv1_2


def create_client_ssl_context(ca_cert=None):
    cafile = os.fspath(ca_cert) if ca_cert is not None else None
    context = ssl.create_default_context(cafile=cafile)
    context.minimum_version = MINIMUM_TLS_VERSION
    return context


def create_server_ssl_context(certfile, keyfile):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = MINIMUM_TLS_VERSION
    context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return context
