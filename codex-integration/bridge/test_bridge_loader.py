"""Exercise a small synthetic PyInstaller archive without importing the pet."""
import importlib.util
import marshal
from pathlib import Path
import struct
import tempfile
import unittest
import zlib

from bridge_loader import OriginalArchive, _COOKIE_FORMAT, _COOKIE_MAGIC, _COOKIE_SIZE


class ArchiveTests(unittest.TestCase):
    def make_archive(self, compressed=False, size_error=0):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        executable = Path(folder.name) / 'fixture.exe'
        self.code = compile('example = 42', 'fixture.py', 'exec')
        module = zlib.compress(marshal.dumps(self.code))
        header = b'PYZ\0' + importlib.util.MAGIC_NUMBER + struct.pack('!I', 12 + len(module))
        modules = marshal.dumps({'fixture': (0, 12, len(module))})
        self.pyz = header + module + modules
        payload = zlib.compress(self.pyz) if compressed else self.pyz
        name = b'PYZ.pyz\0'
        toc = struct.pack('!IIIIBc', 18 + len(name), 0, len(payload),
                          len(self.pyz) + size_error, compressed, b'z') + name
        cookie = struct.pack(_COOKIE_FORMAT, _COOKIE_MAGIC, len(payload) + len(toc) + _COOKIE_SIZE,
                             len(payload), len(toc), 313, b'python313.dll')
        executable.write_bytes(b'fixture' + payload + toc + cookie)
        return OriginalArchive(executable)

    def test_uncompressed_pyz_shares_readonly_exe_buffer(self):
        archive = self.make_archive()
        self.assertIsInstance(archive.pyz, memoryview)
        self.assertIs(archive.pyz.obj, archive.data)
        self.assertTrue(archive.pyz.readonly)
        self.assertIsInstance(archive.read_entry('PYZ.pyz'), bytes)
        self.assertEqual(archive.read_entry('PYZ.pyz'), self.pyz)
        self.assertEqual(archive.module_code('fixture'), self.code)

    def test_compressed_pyz_still_decodes(self):
        archive = self.make_archive(compressed=True)
        self.assertEqual(archive.read_entry('PYZ.pyz'), self.pyz)
        self.assertEqual(archive.module_code('fixture'), self.code)

    def test_both_encodings_reject_bad_entry_size(self):
        for compressed in (False, True):
            with self.subTest(compressed=compressed), self.assertRaisesRegex(RuntimeError, 'Incorrect size'):
                self.make_archive(compressed=compressed, size_error=1)
