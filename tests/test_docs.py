import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
README = ROOT / "README.md"
DOCS = [README] + sorted((ROOT / "docs").glob("*.md"))
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
REFERENCE = re.compile(r"\b(secrets|vars)\.([A-Za-z0-9_]+)")
AUTOMATIC = {"GITHUB_TOKEN"}


def load(name):
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    if True in document:  # YAML 1.1 reads the key "on" as a boolean
        document["on"] = document.pop(True)
    return document


def slug(heading):
    text = re.sub(r"[^\w\s-]", "", heading.strip().lower())
    return re.sub(r"\s", "-", text)


def anchors(path):
    text = path.read_text(encoding="utf-8")
    found = {slug(match.group(1)) for match in re.finditer(r"^#{1,6}\s+(.*)$", text, re.M)}
    return found | set(re.findall(r'<a name="([^"]+)"', text))  # explicit anchors, as terraform-docs writes


def first_cells(path, heading=None):
    """First cells of the table rows, of the '## <heading>' section when one is given."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if heading:
        lines = lines[lines.index("## " + heading) + 1:]
    cells = []
    for line in lines:
        if heading and line.startswith("## "):
            break
        if line.startswith("|") and not set(line) <= set("|- "):
            cells.append(line.split("|")[1].strip())
    return cells


class DocumentationTests(unittest.TestCase):
    def test_relative_links_and_anchors_resolve(self):
        for doc in DOCS:
            for target in LINK.findall(doc.read_text(encoding="utf-8")):
                if re.match(r"[a-z]+:", target):
                    continue
                name, _, anchor = target.replace("\\", "").partition("#")
                path = (doc.parent / name).resolve() if name else doc
                with self.subTest(doc=doc.name, link=target):
                    self.assertTrue(path.is_file(), "missing file")
                    if anchor:
                        self.assertTrue(anchor in anchors(path), "missing anchor in " + path.name)

    def test_every_secret_and_variable_a_workflow_reads_is_in_the_deploy_guide(self):
        guide = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
        used = set()
        for path in WORKFLOWS.glob("*.yaml"):
            used |= {name for _, name in REFERENCE.findall(path.read_text(encoding="utf-8"))}
        for name in sorted(used - AUTOMATIC):
            with self.subTest(name=name):
                self.assertTrue("`" + name + "`" in guide, name + " is read by a workflow but missing in docs/deploy.md")

    def test_the_deploy_guide_documents_no_secret_or_variable_that_no_workflow_reads(self):
        used = set()
        for path in WORKFLOWS.glob("*.yaml"):
            used |= {name for _, name in REFERENCE.findall(path.read_text(encoding="utf-8"))}
        for cell in first_cells(ROOT / "docs" / "deploy.md", "Secrets and variables"):
            for name in re.findall(r"`([A-Za-z0-9_]+)`", cell):
                with self.subTest(name=name):
                    self.assertIn(name, used, name + " is documented in docs/deploy.md but no workflow reads it")

    def test_every_input_is_documented_next_to_its_workflow(self):
        for workflow, doc in (("deploy.yaml", "deploy.md"), ("teardown.yaml", "teardown.md")):
            cells = " ".join(first_cells(ROOT / "docs" / doc))
            for name in load(workflow)["on"]["workflow_dispatch"]["inputs"]:
                with self.subTest(workflow=workflow, input=name):
                    self.assertTrue("`" + name + "`" in cells, name + " is an input of " + workflow + " but missing in docs/" + doc)

    def test_the_stage_table_lists_exactly_the_steps_of_the_deploy_workflow(self):
        job = next(iter(load("deploy.yaml")["jobs"].values()))
        steps = [step["name"] for step in job["steps"] if "name" in step]
        self.assertEqual(first_cells(ROOT / "docs" / "deploy.md", "Stages")[1:], steps)

    def test_the_readme_names_every_workflow_by_its_title(self):
        text = README.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            with self.subTest(workflow=path.name):
                self.assertIn(load(path.name)["name"], text)


if __name__ == "__main__":
    unittest.main()
