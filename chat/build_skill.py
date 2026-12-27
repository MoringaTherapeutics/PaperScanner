"""Build paper-scan.skill from chat/paper-scan plus the scanner's own checking code (single source of truth)."""
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "chat/paper-scan"


def build(out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    stage = out.parent / "paper-scan"
    shutil.rmtree(stage, ignore_errors=True)
    shutil.copytree(SKILL, stage, ignore=shutil.ignore_patterns("__pycache__", "src"))
    src = stage / "scripts/src"
    src.mkdir()
    (src / "__init__.py").write_text("")
    for f in ("database.py", "extraction.py", "llm.py", "quality.py", "units.py"):
        shutil.copy(ROOT / "src" / f, src / f)
    body = (ROOT / "src/fulltext.py").read_text()
    fn = re.search(r"def norm_pmcid.*?(?=\n\n\n)", body, re.S).group(0)
    (src / "fulltext_ids.py").write_text("from __future__ import annotations\n\nimport re\n\n\n" + fn + "\n")
    (stage / "tracking.sql").write_text("\n".join(
        (ROOT / "migrations" / f).read_text() for f in ("004_run_tracking.sql", "005_protocol_scores.sql")))
    shutil.copy(ROOT / "config/species_registry.csv", stage / "species_registry.csv")
    ids = ROOT / "chat/ids.local.json"  # git-ignored, so private IDs stay out of the public repo
    if ids.exists():
        md = (stage / "SKILL.md").read_text()
        for k, v in json.loads(ids.read_text()).items():
            md = md.replace("{{" + k + "}}", v)
        (stage / "SKILL.md").write_text(md)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(stage.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(out.parent))
    return stage


if __name__ == "__main__":
    print(build(Path(sys.argv[1]).resolve()))
