import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
README = ROOT / "README.md"
GUIDE = ROOT / "docs" / "run.md"
DOCS = [README] + sorted((ROOT / "docs").glob("*.md"))
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
REFERENCE = re.compile(r"\b(secrets|vars)\.([A-Za-z0-9_]+)")
EVIDENCE = re.compile(r"\"([a-z%][a-z%-]*\.(?:json|jsonl|log|txt|md))\"")


def load(name):
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    if True in document:
        document["on"] = document.pop(True)
    return document


def slug(heading):
    text = re.sub(r"[^\w\s-]", "", heading.strip().lower())
    return re.sub(r"\s", "-", text)


def anchors(path):
    return {slug(match.group(1)) for match in re.finditer(r"^#{1,6}\s+(.*)$", path.read_text(encoding="utf-8"), re.M)}


def first_cells(path, heading):
    lines = path.read_text(encoding="utf-8").splitlines()
    lines = lines[lines.index("## " + heading) + 1:]
    cells = []
    for line in lines:
        if line.startswith("## "):
            break
        if line.startswith("|") and not set(line) <= set("|- "):
            cells.append(line.split("|")[1].strip())
    return cells


def used_settings():
    used = set()
    for path in WORKFLOWS.glob("*.yaml"):
        used |= {name for _, name in REFERENCE.findall(path.read_text(encoding="utf-8"))}
    return used - {"GITHUB_TOKEN"}


class DocumentationTests(unittest.TestCase):
    def test_relative_links_and_anchors_resolve(self):
        for doc in DOCS:
            for target in LINK.findall(doc.read_text(encoding="utf-8")):
                if re.match(r"[a-z]+:", target):
                    continue
                name, _, anchor = target.partition("#")
                path = (doc.parent / name).resolve() if name else doc
                with self.subTest(doc=doc.name, link=target):
                    self.assertTrue(path.is_file(), "missing file")
                    if anchor:
                        self.assertTrue(anchor in anchors(path), "missing anchor in " + path.name)

    def test_every_setting_a_workflow_reads_is_documented_and_no_other(self):
        documented = {name for cell in first_cells(GUIDE, "Secrets and variables") for name in re.findall(r"`([A-Za-z0-9_]+)`", cell)}
        self.assertEqual(documented, used_settings())

    def test_every_input_is_documented(self):
        documented = [cell.strip("`") for cell in first_cells(GUIDE, "Inputs")[1:]]
        self.assertEqual(documented, list(load("handover.yaml")["on"]["workflow_dispatch"]["inputs"]))

    def test_the_stage_table_lists_exactly_the_steps_of_the_workflow(self):
        steps = [step["name"] for step in load("handover.yaml")["jobs"]["handover"]["steps"]]
        self.assertEqual(first_cells(GUIDE, "Stages")[1:], steps)

    def test_every_evidence_file_the_pipeline_writes_is_documented(self):
        table = " ".join(first_cells(GUIDE, "Evidence"))
        names = set(EVIDENCE.findall((ROOT / "scripts" / "hm_run.py").read_text(encoding="utf-8")))
        self.assertGreater(len(names), 10)
        for name in sorted(names):
            pattern = re.escape(name).replace("%s", "<[a-z]+>")
            with self.subTest(file=name):
                self.assertRegex(table, pattern)

    def test_the_readme_names_every_workflow_by_its_title(self):
        text = README.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            self.assertIn(load(path.name)["name"], text)


if __name__ == "__main__":
    unittest.main()
