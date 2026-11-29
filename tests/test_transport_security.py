import queue
import socket
import ssl
import tempfile
import threading
import unittest

from protocol import MessageReader, send_message
from tests.tls_helpers import create_test_certificate
from transport_security import (
    MINIMUM_TLS_VERSION,
    create_client_ssl_context,
    create_server_ssl_context,
)


class TransportSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.certificate_directory = tempfile.TemporaryDirectory()
        cls.certificate, cls.private_key = create_test_certificate(
            cls.certificate_directory.name
        )

    @classmethod
    def tearDownClass(cls):
        cls.certificate_directory.cleanup()

    def test_contexts_use_tls_12_or_newer_and_verify_server_certificate(self):
        client_context = create_client_ssl_context(self.certificate)
        server_context = create_server_ssl_context(
            self.certificate,
            self.private_key,
        )

        self.assertEqual(client_context.minimum_version, MINIMUM_TLS_VERSION)
        self.assertEqual(server_context.minimum_version, MINIMUM_TLS_VERSION)
        self.assertTrue(client_context.check_hostname)
        self.assertEqual(client_context.verify_mode, ssl.CERT_REQUIRED)

    def test_tls_decrypts_framed_messages_for_the_existing_protocol_reader(self):
        server_raw, client_raw = socket.socketpair()
        server_context = create_server_ssl_context(
            self.certificate,
            self.private_key,
        )
        client_context = create_client_ssl_context(self.certificate)
        received = queue.Queue()

        def server_worker():
            try:
                with server_context.wrap_socket(
                    server_raw,
                    server_side=True,
                ) as server_socket:
                    reader = MessageReader(server_socket)
                    received.put(reader.receive())
                    send_message(server_socket, {
                        "status": "ack",
                        "text": "Encrypted response",
                    })
            except OSError as exc:
                received.put(exc)

        worker = threading.Thread(target=server_worker, daemon=True)
        worker.start()
        try:
            with client_context.wrap_socket(
                client_raw,
                server_hostname="localhost",
            ) as client_socket:
                send_message(client_socket, {
                    "status": "message",
                    "text": "Encrypted request",
                })
                reader = MessageReader(client_socket)
                response = reader.receive()

            request = received.get(timeout=3)
            self.assertEqual(request, {
                "status": "message",
                "text": "Encrypted request",
            })
            self.assertEqual(response["text"], "Encrypted response")
        finally:
            server_raw.close()
            client_raw.close()
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
