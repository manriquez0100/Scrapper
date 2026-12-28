"""Run isolated regression tests without importing FirebaseUploader or contacting external hosts."""
import logging
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


_connect=socket.socket.connect


def offline(*args, **kwargs):
    # On Windows asyncio uses a temporary local TCP pair to wake its own event loop.
    if (sys.platform=='win32' and sys._getframe(1).f_code is socket.socketpair.__code__
            and args[1][0] in ('127.0.0.1','::1')):
        return _connect(*args, **kwargs)
    raise AssertionError("Network disabled during AREPO tests")


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, firebase_uploader=None), \
            patch.object(socket.socket, 'connect', offline), patch.object(socket, 'create_connection', offline), \
            patch.dict(os.environ, AREPO_PILOT='0', AREPO_EMAIL_ENABLED='false', PYTHON_DOTENV_DISABLED='1'):
        class TestLog(logging.FileHandler):
            def __init__(self,*args,**kwargs):
                super().__init__(Path(folder)/'catalog.log',encoding='utf-8',delay=True)
        with patch.object(logging,'FileHandler',TestLog):
            import firestore_catalog
        import arepo_requests
        import arepo_publisher
        firestore_catalog.catalog_writer.db=None
        arepo_requests.DB = Path(folder)/'requests.db'
        arepo_publisher.__file__ = str(Path(folder)/'arepo_publisher.py')
        suite = unittest.defaultTestLoader.loadTestsFromNames([
            'test_arepo_requests', 'test_arepo_evidence', 'test_arepo_service',
            'test_arepo_leases', 'test_arepo_email_trigger', 'test_arepo_outbox',
            'test_firestore_catalog', 'test_manual_catalog', 'test_delivery_dates',
            'test_delivery_normalization',
        ])
        result = unittest.TextTestRunner().run(suite)
        logging.shutdown()
    sys.exit(not result.wasSuccessful())
