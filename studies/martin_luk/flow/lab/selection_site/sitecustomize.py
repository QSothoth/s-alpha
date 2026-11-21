"""Reapply the regression boundary when a test starts a Python interpreter."""
import os

from studies.martin_luk.flow.lab.regression_guard import install_regression_guard, protected

install_regression_guard()

if os.environ.get('RFLOW_LAB_OPEN_LOG'):
    from studies.martin_luk.flow.lab.open_audit import install
    install()
