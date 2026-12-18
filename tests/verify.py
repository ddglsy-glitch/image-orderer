"""Run the standalone project's Python, JavaScript and optional desktop tests."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
QUICK = ('test_project_contract', 'test_cli_contract', 'test_mapping_ownership', 'test_reorder_review', 'test_liquidation')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--quick', action='store_true', help='run only the core Python checks and all JS tests')
    parser.add_argument('--smoke', action='store_true', help='also install twice and verify a fresh WebView2 copy')
    parser.add_argument('--strict', action='store_true', help='treat any skipped Python test as a failure')
    parser.add_argument('-v', '--verbose', action='store_true', help='show individual Python tests')
    args = parser.parse_args()
    for tool in ('git', 'node'):
        if not shutil.which(tool):
            parser.error(f'{tool} is required for development tests')
    if os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS'):
        parser.error('Unset IMAGE_ORDERER_TEST_SCRIPTS to verify the current checkout')
    os.chdir(ROOT)
    sys.dont_write_bytecode = True
    os.environ.update(PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    with TemporaryDirectory(prefix='ImageOrderer-verify-') as scratch:
        os.environ['IMAGE_ORDERER_TEST_STATE_ROOT'] = str(Path(scratch) / 'state')
        loader = unittest.defaultTestLoader
        suite = loader.loadTestsFromNames(QUICK) if args.quick else loader.discover(str(TESTS))
        result = unittest.TextTestRunner(verbosity=2 if args.verbose else 1).run(suite)
        if result.skipped:
            for reason in sorted({reason for _, reason in result.skipped}):
                print('Skipped:', reason, flush=True)
        passed = result.wasSuccessful() and not (args.strict and result.skipped)
        scripts = sorted(TESTS.glob('test_*.cjs'))
        if not scripts:
            parser.error('No JavaScript tests found')
        js = subprocess.run(['node', '--test', *scripts])
        if args.smoke:
            desktop = subprocess.run([sys.executable, '-B', '-X', 'utf8', TESTS / 'smoke.py'])
            passed = passed and desktop.returncode == 0
        return 0 if passed and js.returncode == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
