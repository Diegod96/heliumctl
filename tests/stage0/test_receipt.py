"""Pixel proof from a synthetic PNG, including negative controls."""

import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path

from trials import RUNNER


def chunk(kind, data):
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data))
    )


def png(bits):
    row = b"\x00" + b"".join(bytes([0 if bit == "1" else 255]) * 10 for bit in bits)
    header = struct.pack(">2I5B", len(row) - 1, 40, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(row * 40))
        + chunk(b"IEND", b"")
    )


class ReceiptTests(unittest.TestCase):
    def test_matches_only_the_expected_receipt(self):
        marker = "01a3b45c6789"
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp, "receipt.png")

            def matches(expected):
                return (
                    subprocess.run(
                        [RUNNER, "receipt", image, expected],
                        capture_output=True,
                        check=False,
                        timeout=5,
                    ).returncode
                    == 0
                )

            image.write_bytes(png("10" + format(int(marker, 16), "048b") + "01"))
            self.assertTrue(matches(marker))
            self.assertFalse(matches("01a3b45c6788"))
            image.write_bytes(png("0" * 52))
            self.assertFalse(matches("0" * 12))
