import json
from pathlib import Path
import re
import subprocess
import sys

from .rag import ROOT

SKILLS = ROOT / "skills"
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def read_frontmatter(path):
    start, frontmatter, body = path.read_text(encoding="utf-8").split("---", 2)
    if start.strip():
        raise ValueError("invalid_skill")
    metadata = dict(row.split(": ", 1) for row in frontmatter.strip().splitlines())
    name = metadata["name"]
    description = metadata["description"]
    if name != path.parent.name or len(name) > 64 or not NAME.fullmatch(name):
        raise ValueError("invalid_skill")
    if not description or len(description) > 1024 or "## Нельзя" not in body:
        raise ValueError("invalid_skill")
    return {"name": name, "description": description}, body.strip()


class SkillCatalog:
    def __init__(self):
        self.paths = {}

    def scan(self):
        root = SKILLS.resolve()
        for path in sorted(SKILLS.glob("*/SKILL.md")):
            if path.resolve().parent.parent != root or path.resolve().parent != path.parent.resolve():
                raise ValueError("invalid_skill")
            meta, _ = read_frontmatter(path)
            self.paths[meta["name"]] = path
        return list(self.paths)

    def catalog(self):
        return [read_frontmatter(path)[0] for path in self.paths.values()]

    def read_skill(self, name):
        metadata, body = read_frontmatter(self.paths[name])
        return {**metadata, "body": body}

    def run_script(self, name, filename, arguments):
        if not re.fullmatch(r"[a-z][a-z0-9_]*\.py", filename):
            raise ValueError("invalid_script_path")
        skill_root = self.paths[name].parent.resolve()
        scripts = skill_root / "scripts"
        script = (scripts / filename).resolve()
        if scripts.resolve() != scripts or script.parent != scripts or not script.is_file():
            raise ValueError("invalid_script_path")
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(script)],
            input=json.dumps(arguments, ensure_ascii=False), cwd=skill_root,
            encoding="utf-8", capture_output=True, timeout=8, check=True,
        )
        return json.loads(result.stdout)
