"""Shared Qt bootstrap for the test suite.

Create QApplication before test modules import Qt worker helpers. A QCoreApplication
created during collection cannot later be upgraded to QApplication, which breaks
widget integration tests.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_QT_APP = None


def pytest_configure(config):
    global _QT_APP
    from PyQt5.QtWidgets import QApplication

    _QT_APP = QApplication.instance()
    if _QT_APP is None:
        _QT_APP = QApplication([])
