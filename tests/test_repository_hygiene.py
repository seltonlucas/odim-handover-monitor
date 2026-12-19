import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yaml"))
SOURCES = WORKFLOWS + sorted((ROOT / "scripts").glob("*.py")) + sorted((ROOT / "tests").glob("*.py")) \
    + sorted((ROOT / "collector").glob("*.py")) + sorted((ROOT / "ue").glob("*.sh"))
DOCS = [ROOT / "README.md"] + sorted((ROOT / "docs").glob("*.md"))


def tracked_paths():
    try:
        listing = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        raise unittest.SkipTest("not a git checkout") from None
    return [name.decode("utf-8", "surrogateescape") for name in listing.split(b"\0") if name]


def offenders(paths, bad):
    return ["%s:%d" % (path.relative_to(ROOT), number) for path in paths
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if bad(line)]


class HygieneTests(unittest.TestCase):
    def test_tracked_paths_use_printable_ascii_only(self):
        self.assertEqual([path for path in tracked_paths() if any(not 0x20 <= ord(char) <= 0x7E for char in path)], [])

    def test_sources_and_documents_contain_only_ascii(self):
        self.assertGreater(len(SOURCES), 20)
        self.assertEqual(offenders(SOURCES + DOCS, lambda line: not line.isascii()), [], "English only, no symbols")

    def test_no_line_ends_in_whitespace(self):
        self.assertEqual(offenders(SOURCES + DOCS, lambda line: line != line.rstrip()), [])

    def test_workflows_have_no_banner_comments(self):
        banner = re.compile(r"^\s*#\s*[=*_#-]{4,}\s*$")
        self.assertEqual(offenders(WORKFLOWS, banner.match), [])

    def test_the_github_files_are_written_through_a_quoted_path(self):
        unquoted = re.compile(r">>\s*\$\{?GITHUB_[A-Z_]+")
        self.assertEqual(offenders(WORKFLOWS, unquoted.search), [], 'write to "$GITHUB_ENV", not to $GITHUB_ENV')

    def test_the_shell_scripts_are_executable_in_git(self):
        listing = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-s", "ue"], capture_output=True, text=True).stdout
        modes = dict(reversed(line.split("\t")[0].split()[0:1] + [line.split("\t")[1]]) for line in listing.splitlines()) if listing else {}
        if not modes:
            self.skipTest("not committed yet")
        for path, mode in modes.items():
            self.assertEqual(mode, "100755", path)


if __name__ == "__main__":
    unittest.main()
