import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yaml"))
ASCII_ONLY = WORKFLOWS + sorted((ROOT / "scripts").glob("*.py")) + sorted((ROOT / "tests").glob("*.py"))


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


class SourceTextTests(unittest.TestCase):
    def test_workflows_scripts_and_tests_contain_only_ascii(self):
        offenders = ["%s:%d" % (path.relative_to(ROOT), number) for path in ASCII_ONLY for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if not line.isascii()]
        self.assertEqual(offenders, [], "lines with characters outside ASCII (English only, no accents, no symbols)")

    def test_workflows_have_no_trailing_whitespace(self):
        offenders = ["%s:%d" % (path.relative_to(ROOT), number) for path in WORKFLOWS for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if line != line.rstrip()]
        self.assertEqual(offenders, [])

    def test_workflows_have_no_banner_comments(self):
        banner = re.compile(r"^\s*#\s*[=*_#-]{4,}\s*$")
        offenders = ["%s:%d" % (path.relative_to(ROOT), number) for path in WORKFLOWS for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if banner.match(line)]
        self.assertEqual(offenders, [], "the step names carry the structure; a comment says why, in one line")

    def test_the_github_files_are_written_through_a_quoted_path(self):
        unquoted = re.compile(r">>\s*\$\{?GITHUB_[A-Z_]+")
        offenders = ["%s:%d" % (path.relative_to(ROOT), number) for path in WORKFLOWS for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if unquoted.search(line)]
        self.assertEqual(offenders, [], 'write to "$GITHUB_OUTPUT", not to $GITHUB_OUTPUT')


if __name__ == "__main__":
    unittest.main()
