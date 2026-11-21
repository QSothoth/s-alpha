"""Protect the SL5 profile slice in every regression interpreter."""
import os
from pathlib import Path
import sys
from unittest import SkipTest

from studies.martin_luk.flow.lab.guard import MARTIN, WRITE_FLAGS
from studies.martin_luk.flow.lab.open_audit import install
from studies.martin_luk.flow.lab.regression_guard import install_regression_guard, protected

PROFILES = {MARTIN / 'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}


def restrict_profile(event, args):
    if event == 'subprocess.Popen' and any(
            's.install_guard(profile.load(s.FLOW' in str(token) for token in args[1]):
        raise SkipTest('The historical short replay subprocess loads the complete profile')
    if event == 'open' and not isinstance(args[0], int) and not args[2] & WRITE_FLAGS:
        path = Path(os.fsdecode(args[0])).resolve()
        if path in PROFILES:
            raise SkipTest(f'SL5 permits only the approved profile line range: {path}')


install_regression_guard()
sys.addaudithook(restrict_profile)
install()
