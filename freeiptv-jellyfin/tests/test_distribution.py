"""Check the actual checkout/build context, not just importable workspace code."""
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DistributionTests(unittest.TestCase):
    def test_docker_copy_and_compose_mount_sources_exist(self):
        dockerfile = (ROOT / 'Dockerfile.worker').read_text()
        for line in dockerfile.splitlines():
            if line.startswith('COPY '):
                self.assertTrue((ROOT / line.split()[1]).is_file())
        self.assertTrue((ROOT / 'worker/refresh.py').is_file())
        self.assertTrue((ROOT / 'worker/start-assisted.sh').is_file())

    def test_legacy_worker_entrypoint_can_show_help_without_network(self):
        result = subprocess.run([sys.executable, str(ROOT / 'refresh.py'), '--help'],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--mode', result.stdout)


if __name__ == '__main__':
    unittest.main()
