"""The NVIDIA driver is chosen by ubuntu-drivers, not pinned (D036).

Device detection reads a fake sysfs tree; dpkg answers come from a fake runner, so
these run anywhere. What they cannot show is a real install on NVIDIA hardware: the
test guest has none (docs/TESTING.md).
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'script'))

from workstation import gpu  # noqa: E402

RELEASE = '7.0.0-48-generic'


def fake_dpkg(installed):
    """A dpkg-query that reports `installed` (name -> status) for matching patterns."""
    import fnmatch

    def run(argv, **_):
        patterns = [a for a in argv[3:]]
        lines = [f'{name}\t{status}' for name, status in sorted(installed.items())
                 if any(fnmatch.fnmatch(name, p) for p in patterns)]
        return subprocess.CompletedProcess(argv, 0 if lines else 1, '\n'.join(lines) + '\n', '')
    return run


class SysfsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'sys/bus/pci/devices').mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def device(self, address, vendor, pci_class):
        d = self.root / 'sys/bus/pci/devices' / address
        d.mkdir()
        (d / 'vendor').write_text(vendor + '\n')
        (d / 'class').write_text(pci_class + '\n')

    def load(self, version):
        m = self.root / 'sys/module/nvidia'
        m.mkdir(parents=True)
        (m / 'version').write_text(version + '\n')

    def verify(self, installed):
        return {c['id']: c for c in gpu.verify(str(self.root), run=fake_dpkg(installed),
                                               release=RELEASE)}


class DeviceTest(SysfsCase):
    def test_only_nvidia_display_controllers_count(self):
        self.device('0000:01:00.0', '0x10de', '0x030000')   # the GPU
        self.device('0000:01:00.1', '0x10de', '0x040300')   # its HDMI audio function
        self.device('0000:00:02.0', '0x8086', '0x030000')   # an Intel iGPU
        self.assertEqual(gpu.nvidia_devices(str(self.root)), ['0000:01:00.0'])

    def test_no_pci_tree_means_no_device(self):
        self.assertEqual(gpu.nvidia_devices(str(self.root / 'absent')), [])


class VerifyTest(SysfsCase):
    OPEN_620 = {'nvidia-driver-620-open': 'installed',
                f'linux-modules-nvidia-620-open-{RELEASE}': 'installed'}

    def test_a_loaded_open_driver_with_matching_modules_passes(self):
        self.device('0000:01:00.0', '0x10de', '0x030000')
        self.load('620.73.04')
        checks = self.verify(self.OPEN_620)
        self.assertEqual({c['status'] for c in checks.values()}, {'passed'}, checks)
        self.assertEqual(checks['gpu:driver']['reason'], 'nvidia-driver-620-open')

    def test_an_unplugged_egpu_is_deferred_not_passed(self):
        self.load('620.73.04')
        self.assertEqual(self.verify(self.OPEN_620)['gpu:device']['status'], 'deferred')

    def test_no_driver_fails(self):
        self.device('0000:01:00.0', '0x10de', '0x030000')
        checks = self.verify({'nvidia-driver-620-open': 'config-files'})
        self.assertEqual(checks['gpu:driver']['status'], 'failed')
        self.assertEqual(checks['gpu:driver']['reason'], 'no-nvidia-driver-installed')

    def test_two_branches_fail(self):
        checks = self.verify({'nvidia-driver-595-open': 'installed',
                              'nvidia-driver-620-open': 'installed'})
        self.assertEqual(checks['gpu:driver']['reason'], 'several-driver-branches-installed')

    def test_the_closed_variant_fails(self):
        checks = self.verify({'nvidia-driver-620': 'installed'})
        self.assertEqual(checks['gpu:driver']['status'], 'failed')

    def test_modules_for_another_kernel_fail(self):
        checks = self.verify({'nvidia-driver-620-open': 'installed',
                              'linux-modules-nvidia-620-open-6.9.0-1-generic': 'installed'})
        self.assertEqual(checks['gpu:kernel-modules']['status'], 'failed')

    def test_dkms_modules_are_accepted(self):
        checks = self.verify({'nvidia-driver-620-open': 'installed',
                              'nvidia-dkms-620-open': 'installed'})
        self.assertEqual(checks['gpu:kernel-modules']['status'], 'passed')

    def test_the_old_branch_still_loaded_owes_a_reboot(self):
        self.load('595.112.07')
        checks = self.verify(self.OPEN_620)
        self.assertEqual(checks['gpu:loaded']['status'], 'deferred')
        self.assertIn('reboot', checks['gpu:loaded']['reason'])

    def test_nothing_loaded_owes_a_reboot(self):
        self.assertEqual(self.verify(self.OPEN_620)['gpu:loaded']['status'], 'deferred')

    def test_unreadable_dpkg_state_fails(self):
        def broken(argv, **_):
            return subprocess.CompletedProcess(argv, 2, '', 'error')
        checks = {c['id']: c for c in gpu.verify(str(self.root), run=broken, release=RELEASE)}
        self.assertEqual(checks['gpu:driver']['reason'], 'dpkg-state-unavailable')


class PlaybookTest(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / 'ansible' / 'gpu-driver.yml').read_text()

    def test_it_installs_only_the_nvidia_driver(self):
        # A bare `ubuntu-drivers install` also takes OEM/HWE meta-packages and other
        # vendors' drivers for whatever else it detects.
        self.assertIn('argv: [/usr/bin/ubuntu-drivers, install, nvidia]', self.text)
        self.assertNotIn('ubuntu-drivers, install]', self.text)
        self.assertNotIn('autoinstall', self.text)

    def test_no_version_is_pinned(self):
        self.assertNotRegex(self.text, r'nvidia:\d|nvidia-driver-\d')

    def test_a_missing_device_fails_before_ubuntu_drivers_runs(self):
        # ubuntu-drivers exits 0 having installed nothing when there is no device.
        self.assertLess(self.text.index('devices | length > 0'),
                        self.text.index('/usr/bin/ubuntu-drivers'))

    def test_the_result_is_checked_after_it_runs(self):
        self.assertLess(self.text.index('/usr/bin/ubuntu-drivers'),
                        self.text.index("drivers | length == 1"))


if __name__ == '__main__':
    unittest.main()
