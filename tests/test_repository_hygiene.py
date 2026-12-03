import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def tracked_paths():
    """Every path git tracks, exactly as stored (the -z form is never quoted or escaped)."""
    try:
        listing = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        raise unittest.SkipTest("not a git checkout") from None
    return [name.decode("utf-8", "surrogateescape") for name in listing.split(b"\0") if name]


class TrackedFileNameTests(unittest.TestCase):
    def test_tracked_paths_use_printable_ascii_only(self):
        offenders = [path for path in tracked_paths() if any(not 0x20 <= ord(char) <= 0x7E for char in path)]
        self.assertEqual(offenders, [], "tracked paths outside printable ASCII (invisible or look-alike characters)")

    def test_no_tracked_name_ends_in_whitespace(self):
        offenders = [path for path in tracked_paths() if any(part != part.rstrip() for part in path.split("/"))]
        self.assertEqual(offenders, [], "tracked file or directory names that end in whitespace")


if __name__ == "__main__":
    unittest.main()
