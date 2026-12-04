"""Read a GitHub Actions workflow as data, so a test does not depend on indentation, comments or the order of the text."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def load(filename):
    """The parsed workflow .github/workflows/<filename>."""
    return yaml.safe_load((WORKFLOWS / filename).read_text(encoding="utf-8"))


def triggers(workflow):
    """The `on` mapping. PyYAML follows YAML 1.1 and reads the bare key `on` as the boolean True."""
    return workflow["on"] if "on" in workflow else workflow[True]


def job_steps(workflow, job):
    """The steps of one job, in file order."""
    return workflow["jobs"][job]["steps"]


def find_index(steps, name=None, id=None, running=None):
    """Position of the one step that has this name, this id and a run script containing this text."""
    found = [
        position
        for position, step in enumerate(steps)
        if (name is None or step.get("name") == name)
        and (id is None or step.get("id") == id)
        and (running is None or running in step.get("run", ""))
    ]
    if len(found) != 1:
        raise AssertionError("expected exactly one step with name=%r id=%r running=%r, found %d" % (name, id, running, len(found)))
    return found[0]


def find_step(steps, **criteria):
    """The one step that matches (same criteria as find_index)."""
    return steps[find_index(steps, **criteria)]


def env_of(step):
    return step.get("env") or {}


def strings(node):
    """Every key and value that is a string, at any depth. Comments are not data, so they never appear here."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from strings(key)
            yield from strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from strings(value)


def all_text(workflow):
    """All the strings of a workflow in one block, for checks of the form 'this text appears nowhere'."""
    return "\n".join(strings(workflow))
