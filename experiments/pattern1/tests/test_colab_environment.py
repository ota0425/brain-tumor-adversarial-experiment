"""Regression checks for the Colab host/experiment environment boundary."""
import ast
import csv
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import venv
import zipfile


NOTEBOOK = Path(__file__).resolve().parents[3] / 'pattern1_ablation_colab.ipynb'


def cell_source(index):
    return ''.join(json.loads(NOTEBOOK.read_text())['cells'][index]['source'])


class ColabEnvironmentTests(unittest.TestCase):
    def test_setup_targets_only_isolated_interpreter_and_reuses_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'experiment'
            source = cell_source(2).replace('/content/pattern1_tf220', str(target))
            probe = json.dumps({'python': str(target / 'bin/python'),
                                'tensorflow': '2.20.0', 'gpu': ['/physical_device:GPU:0']})
            inline = 'module://matplotlib_inline.backend_inline'
            with patch.dict(os.environ, {'PYTHONPATH': '/tmp/host-only-path', 'MPLBACKEND': inline}), \
                    patch('subprocess.run') as run, \
                    patch('subprocess.check_output', return_value=probe) as check:
                namespace = {}
                exec(compile(source, 'setup_cell', 'exec'), namespace)
                first_calls = list(run.call_args_list)
                self.assertEqual(len(first_calls), 2)
                for call in first_calls:
                    args = call.args[0]
                    self.assertEqual(args[:3], [sys.executable, '-m', 'pip'])
                    self.assertEqual(args[3:5], ['--python', str(target / 'bin/python')])
                    self.assertNotIn('uninstall', args)
                    self.assertNotIn('PYTHONPATH', call.kwargs['env'])
                    self.assertEqual(call.kwargs['env']['PYTHONNOUSERSITE'], '1')
                self.assertIn('tensorflow[and-cuda]==2.20.0', first_calls[0].args[0])
                self.assertEqual(first_calls[1].args[0][-1], 'check')
                self.assertNotIn('PYTHONPATH', namespace['EXPERIMENT_ENV'])
                self.assertEqual(os.environ['PYTHONPATH'], '/tmp/host-only-path')
                cuda_lib = target / f'lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages/nvidia/cudnn/lib'
                cuda_bin = cuda_lib.parent.parent / 'cuda_nvcc/bin'
                cuda_lib.mkdir(parents=True, exist_ok=True)
                cuda_bin.mkdir(parents=True, exist_ok=True)
                host_library_path = os.environ.get('LD_LIBRARY_PATH')
                exec(compile(source, 'setup_cell_again', 'exec'), namespace)
                self.assertEqual(run.call_count, 2)  # no repeated installation
                self.assertEqual(check.call_args.kwargs['env']['MPLBACKEND'], 'Agg')
                self.assertEqual(os.environ['MPLBACKEND'], inline)
                self.assertEqual(check.call_count, 2)  # GPU checked every time
                self.assertTrue(namespace['EXPERIMENT_ENV']['LD_LIBRARY_PATH'].startswith(str(cuda_lib)))
                self.assertIn(str(cuda_bin), namespace['EXPERIMENT_ENV']['PATH'].split(os.pathsep))
                self.assertEqual(os.environ.get('LD_LIBRARY_PATH'), host_library_path)
                self.assertIn('include-system-site-packages = false',
                              (target / 'pyvenv.cfg').read_text().lower())

    def test_stage_runner_uses_experiment_python_and_environment(self):
        tree = ast.parse(cell_source(8))
        imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
        for node in imports:
            modules = ([a.name for a in node.names] if isinstance(node, ast.Import) else [node.module])
            self.assertNotIn('tensorflow', modules)
        function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'run_stage')
        namespace = {'EXPERIMENT_PYTHON': Path('/tmp/isolated/bin/python'),
                     'SCRIPT': Path('/tmp/repo/experiments/pattern1/run.py'),
                     'CONFIG_PATH': Path('/tmp/drive/config.json'), 'REPO': Path('/tmp/repo'),
                     'EXPERIMENT_ENV': {'PYTHONNOUSERSITE': '1'}, 'subprocess': subprocess}
        exec(compile(ast.Module(body=[function], type_ignores=[]), 'runner', 'exec'), namespace)
        with patch('subprocess.run') as run:
            namespace['run_stage']('prepare')
            self.assertEqual(run.call_args.args[0][0], '/tmp/isolated/bin/python')
            self.assertEqual(run.call_args.kwargs['env'], {'PYTHONNOUSERSITE': '1'})

    def test_real_offline_install_into_environment_without_pip(self):
        # Exercise the documented pip --python path, not just mocked commands.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'isolated'
            venv.EnvBuilder(with_pip=False, system_site_packages=False).create(target)
            module = 'pattern1_isolation_regression_probe'
            wheel = root / (module + '-1.0-py3-none-any.whl')
            files = {
                module + '.py': b'VALUE = 42\n',
                module + '-1.0.dist-info/METADATA':
                    b'Metadata-Version: 2.1\nName: pattern1-isolation-regression-probe\nVersion: 1.0\n',
                module + '-1.0.dist-info/WHEEL':
                    b'Wheel-Version: 1.0\nGenerator: regression-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n',
            }
            records = io.StringIO()
            writer = csv.writer(records)
            for name, data in files.items():
                writer.writerow([name, '', len(data)])
            record_name = module + '-1.0.dist-info/RECORD'
            writer.writerow([record_name, '', ''])
            files[record_name] = records.getvalue().encode()
            with zipfile.ZipFile(wheel, 'w') as z:
                for name, data in files.items():
                    z.writestr(name, data)
            self.assertIsNone(importlib.util.find_spec(module))
            env = os.environ.copy()
            env.pop('PYTHONPATH', None)
            env.pop('PYTHONHOME', None)
            env['PYTHONNOUSERSITE'] = '1'
            command = [sys.executable, '-m', 'pip', '--python', str(target / 'bin/python')]
            subprocess.run(command + ['install', '--no-index', '--disable-pip-version-check', str(wheel)],
                           env=env, check=True, capture_output=True, text=True)
            subprocess.run(command + ['check'], env=env, check=True, capture_output=True)
            value = subprocess.check_output([str(target / 'bin/python'), '-c',
                                             f'import {module}; print({module}.VALUE)'], env=env, text=True)
            self.assertEqual(value.strip(), '42')
            self.assertIsNone(importlib.util.find_spec(module))


if __name__ == '__main__':
    unittest.main()
