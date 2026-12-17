"""The NVIDIA driver, chosen by ubuntu-drivers rather than pinned (D036).

The gpu stage runs `ubuntu-drivers install nvidia`, which installs the branch Ubuntu
recommends for the GPU it finds, with the matching signed prebuilt kernel modules.
A pinned branch went stale: the manifest named 595 while Ubuntu 26.04 recommended
620, and the two cannot be installed together.

ubuntu-drivers exits 0 and installs nothing when it finds no device, which on an
eGPU machine with the enclosure unplugged would read as a successful stage. So the
device is detected here, before it runs, and its absence fails the stage.

Verification checks the machine, not a version number: one open driver branch is
installed, its kernel modules match the running kernel, and the module that is
loaded is that branch (otherwise a reboot is owed).
"""
import os
import re
import subprocess
from pathlib import Path

PCI_VENDOR_NVIDIA = '0x10de'
# PCI base class 0x03: display controllers (VGA, 3D, other).
DISPLAY_CLASS_PREFIX = '0x03'
DRIVER_PACKAGE = re.compile(r'nvidia-driver-(\d+)(-server)?(-open)?')


def nvidia_devices(sys_root='/'):
    """PCI addresses of NVIDIA display controllers on the bus, sorted."""
    base = Path(sys_root) / 'sys/bus/pci/devices'
    found = []
    try:
        devices = sorted(base.iterdir())
    except OSError:
        return found
    for device in devices:
        try:
            vendor = (device / 'vendor').read_text().strip().lower()
            pci_class = (device / 'class').read_text().strip().lower()
        except OSError:
            continue
        if vendor == PCI_VENDOR_NVIDIA and pci_class.startswith(DISPLAY_CLASS_PREFIX):
            found.append(device.name)
    return found


def installed_packages(patterns, run=subprocess.run):
    """Names dpkg reports fully installed, among packages matching the patterns."""
    result = run(['dpkg-query', '-W', '-f=${binary:Package}\t${db:Status-Status}\n', *patterns],
                 capture_output=True, text=True, timeout=30, check=False)
    # 1 means some pattern matched nothing, which is an answer, not a failure.
    if result.returncode not in (0, 1):
        raise OSError('dpkg state unavailable')
    names = []
    for line in result.stdout.splitlines():
        name, _, status = line.partition('\t')
        if status == 'installed':
            names.append(name.split(':')[0])
    return sorted(names)


def driver_branches(names):
    """(branch, package) for each installed nvidia-driver-* metapackage."""
    branches = []
    for name in names:
        match = DRIVER_PACKAGE.fullmatch(name)
        if match:
            branches.append((match.group(1), name))
    return branches


def loaded_version(sys_root='/'):
    """The version of the loaded nvidia kernel module, or None when none is loaded."""
    try:
        return (Path(sys_root) / 'sys/module/nvidia/version').read_text().strip() or None
    except OSError:
        return None


def probe(sys_root='/', run=subprocess.run):
    """What the gpu stage needs to know, as one JSON-serialisable record."""
    return {'devices': nvidia_devices(sys_root),
            'drivers': [p for _, p in driver_branches(
                installed_packages(['nvidia-driver-*'], run=run))]}


def verify(sys_root='/', run=subprocess.run, release=None):
    """Checks for the gpu profile. The stage must have run for these to pass."""
    checks = []
    devices = nvidia_devices(sys_root)
    if devices:
        checks.append({'id': 'gpu:device', 'status': 'passed',
                       'reason': f'{len(devices)}-nvidia-display-controller'})
    else:
        # The driver can be correct while an eGPU is unplugged: not a failure of the
        # install, but nothing here has been exercised either.
        checks.append({'id': 'gpu:device', 'status': 'deferred',
                       'reason': 'no-nvidia-device-visible-connect-the-egpu'})
    try:
        branches = driver_branches(installed_packages(['nvidia-driver-*'], run=run))
    except (OSError, subprocess.SubprocessError):
        return checks + [{'id': 'gpu:driver', 'status': 'failed',
                          'reason': 'dpkg-state-unavailable'}]
    if not branches:
        return checks + [{'id': 'gpu:driver', 'status': 'failed',
                          'reason': 'no-nvidia-driver-installed'}]
    if len(branches) > 1:
        return checks + [{'id': 'gpu:driver', 'status': 'failed',
                          'reason': 'several-driver-branches-installed'}]
    branch, package = branches[0]
    if not package.endswith('-open'):
        # Every branch from 560 up prefers the open kernel modules, and the review
        # chose them (D036); a closed variant was installed by something else.
        return checks + [{'id': 'gpu:driver', 'status': 'failed',
                          'reason': f'{package}-is-not-the-open-variant'}]
    checks.append({'id': 'gpu:driver', 'status': 'passed', 'reason': package})

    release = release or os.uname().release
    modules = [f'linux-modules-nvidia-{branch}-open-{release}', f'nvidia-dkms-{branch}-open']
    try:
        present = installed_packages(modules, run=run)
    except (OSError, subprocess.SubprocessError):
        present = []
    checks.append({'id': 'gpu:kernel-modules',
                   'status': 'passed' if present else 'failed',
                   'reason': present[0] if present else f'no-{branch}-open-modules-for-{release}'})

    loaded = loaded_version(sys_root)
    if loaded is None:
        checks.append({'id': 'gpu:loaded', 'status': 'deferred',
                       'reason': 'driver-not-loaded-reboot-owed'})
    elif loaded.split('.')[0] != branch:
        checks.append({'id': 'gpu:loaded', 'status': 'deferred',
                       'reason': f'{loaded}-loaded-reboot-to-load-{branch}'})
    else:
        checks.append({'id': 'gpu:loaded', 'status': 'passed', 'reason': loaded})
    return checks

