from __future__ import annotations

"""
Guard: every Python file of the project compiles, and the scheduled finance dunning job imports.

finance/dunning.py lost its indentation in a commit on 18 Nov 2026 ("centralization") and nothing noticed: it is
only imported by the dunning trigger / scheduler, so no page or test touched it and the job silently could not run.
"""

import importlib
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

SKIP_DIRS = {'venv', '.venv', 'env', 'node_modules', '.git', 'staticfiles', 'scratch', '__pycache__'}


class ModulesCompileTests(SimpleTestCase):
    def test_every_project_file_compiles(self):
        root = Path(settings.BASE_DIR)
        broken = []
        for path in root.rglob('*.py'):
            if SKIP_DIRS & set(path.relative_to(root).parts):
                continue
            try:
                compile(path.read_bytes(), str(path), 'exec')
            except SyntaxError as e:
                broken.append(f'{path.relative_to(root)}:{e.lineno}: {e.msg}')
        self.assertEqual(broken, [], 'These files do not compile (they cannot be imported).')

    def test_dunning_job_imports(self):
        dunning = importlib.import_module('finance.dunning')
        self.assertTrue(callable(dunning.run_dunning_cycle))
