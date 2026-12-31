"""Run AREPO acceptance and regression tests without connecting to live services."""
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SUITES = """test_arepo_requests
test_arepo_service
test_arepo_evidence
test_arepo_reconciliation
test_arepo_validity
test_arepo_outbox
test_meta_workflow
test_meta_intake
test_meta_scanner_coverage
test_arepo_leases
test_arepo_email_trigger
test_arepo_dispatch
test_arepo_incremental_cycle
test_arepo_followups
test_arepo_conversion
test_arepo_operations
test_arepo_transport
test_meta_incremental
test_meta_pilot_clock
test_meta_pilot_review
test_arepo_search_recovery
test_meta_reader_integration""".split()


def offline(*args, **kwargs):
    raise AssertionError('Prueba local. Se bloqueó una conexión externa o el inicio de Edge.')


def main():
    from selenium import webdriver
    connect = socket.socket.connect

    def local_only(sock, address):
        # asyncio on Windows uses a local socket pair.
        if isinstance(address, tuple) and address[0] in ('127.0.0.1', '::1'):
            return connect(sock, address)
        return offline()

    stub = SimpleNamespace(FirebaseUploader=lambda: SimpleNamespace(enabled=False, db=None))
    with TemporaryDirectory() as root, patch.dict(os.environ, AREPO_PILOT='0', AREPO_EMAIL_ENABLED='false'), \
            patch.dict(sys.modules, firebase_uploader=stub), patch.object(webdriver, 'Edge', offline), \
            patch.object(socket.socket, 'connect', local_only), patch.object(socket, 'create_connection', offline):
        import arepo_requests
        with patch.object(arepo_requests, 'DB', Path(root) / 'offline.sqlite3'):
            suite = unittest.defaultTestLoader.loadTestsFromNames(SUITES)
            return 0 if unittest.TextTestRunner(verbosity=0).run(suite).wasSuccessful() else 1


if __name__ == '__main__':
    sys.exit(main())
