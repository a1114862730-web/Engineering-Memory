"""Deterministic authority and mapped object attacks; no registry modifications."""
from contextlib import ExitStack
import copy
from pathlib import Path
import struct
import sys

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'console'))
from console_runtime import management_defender_origin as d
from console_runtime import windows_installation as w


@pytest.mark.parametrize("version", ["4.18.26080.4-0", "4.19.1.12-2"])
def test_exact_registered_version_not_highest_or_fixed(version):
    p = rf'C:\ProgramData\Microsoft\Windows Defender\Platform\{version}\MpOav.dll'
    assert str(d.registered_path('"' + p + '"', r'C:\ProgramData')) == p


def test_registered_placeholder_uses_known_folder_not_environment(monkeypatch):
    monkeypatch.setenv('ProgramData', r'C:\attacker')
    suffix = r'Microsoft\Windows Defender\Platform\4.18.1.1-0\MpOav.dll'
    assert d.registered_path('"%ProgramData%\\' + suffix + '"', r'C:\ProgramData', expandable=True) == Path(r'C:\ProgramData') / suffix
    for value in ('%TEMP%\\' + suffix, '%ProgramData%\\%version%\\MpOav.dll'):
        with pytest.raises(w.WindowsInstallationError):
            d.registered_path(value, r'C:\ProgramData', expandable=True)


@pytest.mark.parametrize("path", [
    r'C:\Users\user\MpOav.dll', r'C:\ProgramData\MpOav.dll',
    r'C:\ProgramData\Microsoft\Windows Defender\Platform\4.18.1.1-0\other.dll',
    r'C:\ProgramData\Microsoft\Windows Defender\Platform\4.18.1.1-0\extra\MpOav.dll',
    r'%ProgramData%\Microsoft\Windows Defender\Platform\4.18.1.1-0\MpOav.dll',
    r'\\server\share\MpOav.dll', r'C:\ProgramData\Microsoft\Windows Defender\Platform\latest\MpOav.dll',
    r'C:\ProgramData\Microsoft\Windows Defender\Platform\..\MpOav.dll',
    '"C:\\ProgramData\\Microsoft\\Windows Defender\\Platform\\4.18.1.1-0\\MpOav.dll" argument',
])
def test_signed_name_and_path_categories_are_insufficient(path):
    with pytest.raises(w.WindowsInstallationError):
        d.registered_path(path, r'C:\ProgramData')


def test_registry_acl_positive_readers_and_creator_owner():
    d.check_acl('S-1-5-18', [(0, 0, 0xF003F, 'S-1-5-18'),
        (0, 0, 0x20019, 'S-1-5-32-545'), (0, 2, 0xF003F, 'S-1-3-0')])


@pytest.mark.parametrize("mask", [2, 4, 32, 0x10000, 0x40000, 0x80000, 0x10000000, 0x40000000])
@pytest.mark.parametrize("sid", ['S-1-5-21-1-2-3-1003', 'S-1-5-80-1913148863-3492339771-4165695881-2087618961-4109116736'])
def test_current_user_or_service_write_does_not_become_trusted(mask, sid):
    with pytest.raises(w.WindowsInstallationError, match='REGISTRY_WRITABLE'):
        d.check_acl('S-1-5-18', [(0, 0, mask, sid)])


@pytest.mark.parametrize("owner,aces", [('S-1-5-21-1', []), ('S-1-5-18', None), ('S-1-5-18', [(5, 0, 1, 'S-1-5-18')])])
def test_unknown_registry_security_refuses(owner, aces):
    with pytest.raises(w.WindowsInstallationError):
        d.check_acl(owner, aces)


def test_origin_rechecks_exact_registration_and_never_rebinds(monkeypatch):
    p = Path(r'C:\ProgramData\Microsoft\Windows Defender\Platform\4.18.1.1-0\MpOav.dll')
    state = {'path': w.path_key(p), 'registry': {'last_write': 1}}
    monkeypatch.setattr(d, 'source_snapshot', lambda stack: copy.deepcopy(state))
    with ExitStack() as stack:
        origin = d.Origin(stack, p)
        origin.check()
        state['registry']['last_write'] = 2
        with pytest.raises(w.WindowsInstallationError, match='SOURCE_CHANGED'):
            origin.check()
        with pytest.raises(w.WindowsInstallationError, match='REGISTERED_OBJECT_MISMATCH'):
            d.Origin(stack, p.parent / 'other.dll')


def pe():
    raw = bytearray(0x600)
    raw[:2] = b'MZ'
    struct.pack_into('<I', raw, 60, 0x80)
    raw[0x80:0x84] = b'PE\0\0'
    struct.pack_into('<HH', raw, 0x84, 0x8664, 2)
    struct.pack_into('<H', raw, 0x94, 240)
    opt = 0x98
    struct.pack_into('<H', raw, opt, 0x20b)
    struct.pack_into('<Q', raw, opt + 24, 0x180000000)
    struct.pack_into('<II', raw, opt + 56, 0x3000, 0x200)
    struct.pack_into('<I', raw, opt + 108, 16)
    struct.pack_into('<II', raw, opt + 152, 0x2000, 12)
    for index, (rva, pos, flags) in enumerate([(0x1000, 0x200, 0x60000020), (0x2000, 0x400, 0x42000040)]):
        section = opt + 240 + 40 * index
        struct.pack_into('<IIII', raw, section + 8, 0x200, rva, 0x200, pos)
        struct.pack_into('<I', raw, section + 36, flags)
    struct.pack_into('<Q', raw, 0x220, 0x180001080)
    struct.pack_into('<IIHH', raw, 0x400, 0x1000, 12, 0xA020, 0)
    image = bytearray(0x3000)
    image[:0x200] = raw[:0x200]
    image[0x1000:0x1200] = raw[0x200:0x400]
    image[0x2000:0x2200] = raw[0x400:0x600]
    return raw, image


@pytest.mark.parametrize('delta', [0, 0x40000, -0x10000])
def test_pinned_signed_bytes_match_actual_executable_after_relocation(delta):
    raw, image = pe()
    struct.pack_into('<Q', image, 0x1020, 0x180001080 + delta)
    result = d.executable_binding(raw, 0x180000000 + delta, lambda a, n: bytes(image[a:a+n]))
    assert result['executable_sections'] == 1 and len(result['mapped_code_sha256']) == 64


def test_loader_actual_imagebase_is_exact_not_arbitrary_header_exception():
    raw, image = pe()
    base = 0x180040000
    struct.pack_into('<Q', image, 0x98 + 24, base)
    struct.pack_into('<Q', image, 0x1020, base + 0x1080)
    assert d.executable_binding(raw, base, lambda a,n: bytes(image[a:a+n]))['executable_sections'] == 1
    struct.pack_into('<Q', image, 0x98 + 24, base + 1)
    with pytest.raises(w.WindowsInstallationError, match='MAPPED_HEADERS_MISMATCH'):
        d.executable_binding(raw, base, lambda a,n: bytes(image[a:a+n]))


@pytest.mark.parametrize('fault', ['code', 'header', 'writable', 'relocation', 'bounds', 'oversize', 'sections', 'overlap'])
def test_mapped_or_disk_object_faults_refuse(fault):
    raw, image = pe()
    if fault == 'code': image[0x1030] ^= 1
    if fault == 'header': image[3] ^= 1
    if fault == 'writable': struct.pack_into('<I', raw, 0x98 + 240 + 36, 0xE0000020)
    if fault == 'relocation': struct.pack_into('<H', raw, 0x408, 0x3020)
    if fault == 'bounds': struct.pack_into('<I', raw, 0x404, 0)
    if fault == 'oversize': struct.pack_into('<I', raw, 0x98 + 56, d.MAX_IMAGE + 1)
    if fault == 'sections': struct.pack_into('<H', raw, 0x86, 97)
    if fault == 'overlap': struct.pack_into('<I', raw, 0x98 + 240 + 40 + 12, 0x1100)
    if fault not in ('code', 'header'): image[:0x200] = raw[:0x200]
    with pytest.raises(w.WindowsInstallationError):
        d.executable_binding(raw, 0x180000000, lambda a, n: bytes(image[a:a+n]))
