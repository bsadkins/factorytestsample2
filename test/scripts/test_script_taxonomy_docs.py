"""Tests for scripts/generate_taxonomy_docs.py."""

from pathlib import Path

import generate_taxonomy_docs as taxonomy
import pytest

from common.categories import LIFECYCLE_CATEGORIES, RCA_CATEGORIES


def test_block_lists_every_category_once() -> None:
    block = taxonomy.render_block()
    lines = block.splitlines()

    assert lines[0] == taxonomy.START_MARKER
    assert lines[-1] == taxonomy.END_MARKER
    for name, definition in {**RCA_CATEGORIES, **LIFECYCLE_CATEGORIES}.items():
        assert sum(1 for line in lines if line.startswith(f"| {name} |")) == 1
        assert definition in block
    assert sum(1 for line in lines if line.startswith("| ") and "---" not in line) == (
        len(RCA_CATEGORIES) + len(LIFECYCLE_CATEGORIES) + 2
    )
    assert "### RCA categories (16)" in block
    assert "### Resilience lifecycle categories (20)" in block


def test_heading_level_and_cell_escaping() -> None:
    assert "## RCA categories" in taxonomy.render_block(heading_level=2)
    assert taxonomy.render_table({"A|B": "x | y"}).splitlines()[-1] == "| A\\|B | x \\| y |"


def doc(tmp_path: Path, middle: str = "stale\n") -> Path:
    path = tmp_path / "prompts.md"
    path.write_text(
        f"# Prompts\n\nIntro.\n\n{taxonomy.START_MARKER}\n{middle}{taxonomy.END_MARKER}\n\n## After\n", encoding="utf-8"
    )
    return path


def test_write_then_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = doc(tmp_path)

    assert taxonomy.main(["--check", str(path)]) == 1
    assert "out of date" in capsys.readouterr().err
    assert taxonomy.main(["--write", str(path)]) == 0

    content = path.read_text(encoding="utf-8")
    assert content.startswith("# Prompts\n\nIntro.\n\n")
    assert content.endswith(f"{taxonomy.END_MARKER}\n\n## After\n")
    assert taxonomy.render_block() in content
    assert "stale" not in content
    assert taxonomy.main(["--check", str(path)]) == 0
    assert taxonomy.main(["--write", str(path)]) == 0
    assert path.read_text(encoding="utf-8") == content


@pytest.mark.parametrize(
    "body",
    [
        "# No markers\n",
        f"{taxonomy.END_MARKER}\n{taxonomy.START_MARKER}\n",
        f"{taxonomy.START_MARKER}\n{taxonomy.END_MARKER}\n{taxonomy.START_MARKER}\n{taxonomy.END_MARKER}\n",
    ],
)
def test_bad_markers_fail(tmp_path: Path, body: str) -> None:
    path = tmp_path / "prompts.md"
    path.write_text(body, encoding="utf-8")
    assert taxonomy.main(["--check", str(path)]) == 2
    assert taxonomy.main(["--write", str(path)]) == 2


def test_missing_file_and_print_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert taxonomy.main(["--check", str(tmp_path / "missing.md")]) == 2
    assert taxonomy.main([]) == 0
    assert capsys.readouterr().out.strip() == taxonomy.render_block()
