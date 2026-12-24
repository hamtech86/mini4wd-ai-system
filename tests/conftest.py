"""Shared Qt application fixture for widget and worker integration tests."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session", autouse=True)
def qt_application():
    # Initialize after test modules are imported, but before the first test.
    # This prevents a module-level QCoreApplication from blocking QWidget tests.
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app
