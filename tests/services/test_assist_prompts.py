"""ASI-015: загрузчик системного промпта ассистента."""

from __future__ import annotations

from importlib.resources import files

import pytest

from cod_doc.core.skills import SKILLS_ROOT, _parse_frontmatter
from cod_doc.services.assist_service import prompts

FILES = [
    "modes/discuss.md",
    "modes/generate.md",
    "modes/check.md",
    "lenses/question.md",
    "lenses/document.md",
]


def _body(rel: str) -> str:
    return _parse_frontmatter((SKILLS_ROOT / "assist" / rel).read_text(encoding="utf-8"))[1]


def test_system_prompt_is_skill_plus_mode_plus_lens() -> None:
    got = prompts.system_prompt(mode="discuss", lens_prompt="lenses/question.md")
    # блок схемы SKILL.md модели не идёт: схему своего шага даёт цикл хода (ASI-043)
    head, _, rest = _body("SKILL.md").partition(prompts.SCHEMA_START)
    skill = head.rstrip("\n") + "\n\n" + rest.partition(prompts.SCHEMA_END)[2].lstrip("\n")
    want = "\n\n".join((skill, _body("modes/discuss.md"), _body("lenses/question.md")))
    assert got == want
    assert '"action"' not in got
    assert not got.startswith("---")


def test_missing_lens_file_raises_with_path() -> None:
    with pytest.raises(FileNotFoundError, match=r"nope\.md"):
        prompts.system_prompt(mode="discuss", lens_prompt="lenses/nope.md")
    assert not prompts.lens_prompt_exists("lenses/nope.md")
    assert prompts.lens_prompt_exists("lenses/question.md")


@pytest.mark.parametrize("rel", ["../SKILL.md", "/etc/passwd", "modes/../../x.md"])
def test_path_escape_rejected(rel: str) -> None:
    with pytest.raises(ValueError, match="relative"):
        prompts.load(rel)


@pytest.mark.parametrize("rel", FILES)
def test_prompt_files_exist_for_all_modes(rel: str) -> None:
    text = (SKILLS_ROOT / "assist" / rel).read_text(encoding="utf-8")
    assert text.strip()
    assert len(text.splitlines()) <= 60


def test_prompts_ship_in_package() -> None:
    res = files("cod_doc") / "skills/assist/modes/discuss.md"
    assert res.read_text(encoding="utf-8").strip()
    pyproject = (SKILLS_ROOT.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert '"skills/**/*.md"' in pyproject
