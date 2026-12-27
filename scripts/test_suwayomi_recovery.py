"""Exercise the restart path without touching Docker or the live queue."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('watchdog', Path(__file__).with_name('suwayomi-queue-watchdog.py'))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def queue(*ids):
    return dict(state='STARTED' if ids else 'STOPPED', queue=[
        dict(state='ERROR' if i == 4 else 'QUEUED', chapter=dict(id=i, isDownloaded=False),
             progress=0, tries=0) for i in ids])


class Recovery(unittest.TestCase):
    def test_restart_and_restore(self):
        q = queue(1, 2, 3, 4)
        with tempfile.TemporaryDirectory() as d, patch.object(w.time, 'sleep'), \
                patch.object(w, 'status', side_effect=[q, q, q, q, queue(2), queue(2), queue(2), queue(2, 3)]), \
                patch.object(w.subprocess, 'run') as restart, patch.object(w, 'api') as api:
            root = Path(d)
            api.side_effect = [RuntimeError(), {'c1': {'isDownloaded': True}, 'c3': {'isDownloaded': False}}, {}]
            w.run(root)
            with patch.object(w.time, 'time', return_value=w.time.time() + 901):
                w.run(root)
            restart.assert_called_once_with(['/usr/bin/docker', 'restart', '-t', '60', 'suwayomi'],
                                            timeout=100, check=True)
            self.assertEqual(json.loads((root / 'last-recovery.json').read_text()), [1, 2, 3])
            self.assertIn('ids:[3]', api.call_args.args[0])
