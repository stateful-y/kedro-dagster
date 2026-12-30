from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from kedro.io import AbstractDataset
from pydantic import ValidationError

from kedro_dagster.config import KedroDagsterConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_ROOT = REPO_ROOT / "docs"
DATASETS_SRC = REPO_ROOT / "src" / "kedro_dagster" / "datasets"

# Fenced ```yaml blocks, with or without attributes such as ``title="catalog.yml"``. The
# indentation is kept, so that nested fences (inside MkDocs tabs) are dedented correctly.
YAML_BLOCK = re.compile(r"^([ \t]*)```+[ \t]*yaml\b[^\n]*$(.*?)^\1```+[ \t]*$", re.M | re.S)

# Opt-out marker placed on the line before a fence. It is an HTML comment, which renders
# as nothing.
SKIP_MARKER = "<!-- dagster-config-test: skip -->"

# A block is treated as dagster.yml configuration when its top-level keys are a
# non-empty subset of the config's fields. This keeps catalog.yml,
# credentials.yml and parameter snippets out of scope without marking each one.
CONFIG_FIELDS = set(KedroDagsterConfig.model_fields)

# Line that includes a file, in the pages whose YAML examples must come from the scenario
# folders that the tests run.
SNIPPET_LINE = re.compile(r'^[ \t]*--8<--[ \t]+"([^"]+)"[ \t]*$')
SCENARIOS_DIR = "tests/scenarios/partitions/"


def unincluded_yaml_blocks(text: str, repo_root: Path = REPO_ROOT) -> list[str]:
    """Report the YAML blocks of a page that are not included from a scenario folder.

    Each fenced YAML block must hold exactly one snippet line (``--8<-- "<path>"``)
    and nothing else, and the path must name an existing file under
    `tests/scenarios/partitions/`. A path may end with a line range (``:3:10``) or
    with the name of a section (``:range_runs``), which the file must mark with
    ``--8<-- [start:<name>]``.

    Parameters
    ----------
    text : str
        Text of a documentation page.
    repo_root : Path
        Root that snippet paths are resolved against.

    Returns
    -------
    list[str]
        One message per block that breaks the rule, with the line of its fence.
    """
    problems = []
    for match in YAML_BLOCK.finditer(text):
        line_no = text.count("\n", 0, match.start()) + 1
        lines = [line for line in match.group(2).splitlines() if line.strip()]
        snippets = [SNIPPET_LINE.match(line) for line in lines]
        if len(lines) != 1 or snippets[0] is None:
            problems.append(f"line {line_no}: the block is typed inline, not included with one snippet line")
            continue
        target = re.sub(r"(:-?\d+)+$", "", snippets[0].group(1))
        target, _, section = target.partition(":")
        if not target.startswith(SCENARIOS_DIR):
            problems.append(f"line {line_no}: {target} is not under {SCENARIOS_DIR}")
        elif not (repo_root / target).is_file():
            problems.append(f"line {line_no}: {target} does not exist")
        elif section and f"--8<-- [start:{section}]" not in (repo_root / target).read_text(encoding="utf-8"):
            problems.append(f"line {line_no}: {target} has no section '{section}'")
    return problems


def _iter_yaml_blocks(paths: list[Path]) -> list[tuple[str, int, str, object]]:
    """Collect the fenced YAML blocks of the given files.

    Parameters
    ----------
    paths : list[Path]
        Markdown pages or Python modules, whose docstrings hold the same fences.

    Returns
    -------
    list[tuple[str, int, str, object]]
        Tuples of relative path, 1-indexed line of the opening fence, the
        dedented YAML body, and the parsed body (`None` when it is not valid
        YAML). Blocks preceded by the skip marker are left out.
    """
    blocks = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for match in YAML_BLOCK.finditer(text):
            indent, body = match.group(1), match.group(2)
            line_no = text.count("\n", 0, match.start()) + 1

            preceding = text[: match.start()].rstrip().rsplit("\n", 1)[-1].strip()
            if preceding == SKIP_MARKER:
                continue

            if indent:
                body = "\n".join(line.removeprefix(indent) for line in body.splitlines())

            try:
                parsed = yaml.safe_load(body)
            except yaml.YAMLError:
                # A block that is not valid YAML matches no kind of example.
                parsed = None
            blocks.append((str(path.relative_to(REPO_ROOT)), line_no, body, parsed))
    return blocks


def _iter_config_examples() -> list[tuple[str, int, str]]:
    """Collect dagster.yml examples from the documentation.

    Returns
    -------
    list[tuple[str, int, str]]
        Tuples of relative path, 1-indexed line of the opening fence, and the
        dedented YAML body.
    """
    return [
        (source, line_no, body)
        for source, line_no, body, parsed in _iter_yaml_blocks(sorted(DOCS_ROOT.rglob("*.md")))
        if isinstance(parsed, dict) and parsed and set(parsed) <= CONFIG_FIELDS
    ]


def _iter_partitioned_dataset_examples() -> list[tuple[str, int, str, dict]]:
    """Collect the catalog entries of `DagsterPartitionedDataset` shown to users.

    The entries come from the documentation and from the docstrings of
    `kedro_dagster.datasets`.

    Returns
    -------
    list[tuple[str, int, str, dict]]
        Tuples of relative path, 1-indexed line of the opening fence, the
        dataset name, and its catalog entry.
    """
    paths = sorted(DOCS_ROOT.rglob("*.md")) + sorted(DATASETS_SRC.glob("*.py"))
    examples = []
    for source, line_no, _, parsed in _iter_yaml_blocks(paths):
        if not isinstance(parsed, dict):
            continue
        for name, entry in parsed.items():
            if isinstance(entry, dict) and str(entry.get("type", "")).endswith("DagsterPartitionedDataset"):
                examples.append((source, line_no, str(name), entry))
    return examples


CONFIG_EXAMPLES = _iter_config_examples()


def test_documentation_contains_config_examples():
    """The collector finds dagster.yml examples, so a passing suite is not vacuous."""
    assert CONFIG_EXAMPLES, "No dagster.yml examples found in docs. The collector is likely broken."


def test_collector_reads_fences_with_attributes(tmp_path, monkeypatch):
    """A fence with a title is collected like a fence without one."""
    monkeypatch.setattr("tests.test_docs_config_examples.REPO_ROOT", tmp_path)
    page = tmp_path / "page.md"
    page.write_text('```yaml\na: 1\n```\n\n```yaml title="dagster.yml"\nb: 2\n```\n', encoding="utf-8")
    assert [(line_no, parsed) for _, line_no, _, parsed in _iter_yaml_blocks([page])] == [(1, {"a": 1}), (5, {"b": 2})]


@pytest.mark.parametrize(
    ("source", "line_no", "body"),
    CONFIG_EXAMPLES,
    ids=[f"{source}:{line_no}" for source, line_no, _ in CONFIG_EXAMPLES],
)
def test_documented_config_example_parses(source, line_no, body):
    """Every documented dagster.yml example validates against KedroDagsterConfig."""
    try:
        parsed = yaml.safe_load(body)
    except yaml.YAMLError as exc:
        pytest.fail(f"{source}:{line_no} is not valid YAML: {exc}")

    try:
        KedroDagsterConfig(**parsed)
    except ValidationError as exc:
        pytest.fail(
            f"{source}:{line_no} does not validate against KedroDagsterConfig.\n"
            f"Mark it with '{SKIP_MARKER}' if it is intentionally partial.\n{exc}"
        )


PARTITIONED_DATASET_EXAMPLES = _iter_partitioned_dataset_examples()


def test_documentation_contains_partitioned_dataset_examples():
    """The collector finds catalog entries in the docs and in the docstrings."""
    sources = {source for source, _, _, _ in PARTITIONED_DATASET_EXAMPLES}
    assert any(source.startswith("docs/") for source in sources)
    assert any(source.startswith("src/") for source in sources)


@pytest.mark.parametrize(
    ("source", "line_no", "name", "entry"),
    PARTITIONED_DATASET_EXAMPLES,
    ids=[f"{source}:{line_no}:{name}" for source, line_no, name, _ in PARTITIONED_DATASET_EXAMPLES],
)
def test_documented_partitioned_dataset_instantiates(source, line_no, name, entry):
    """Every documented `DagsterPartitionedDataset` entry builds a dataset, its partition definition and its mappings."""
    try:
        dataset = AbstractDataset.from_config(name, entry)
        # The constructor only resolves the classes. These two methods pass them their arguments.
        dataset._get_partitions_definition()
        dataset._get_partition_mappings()
    except Exception as exc:  # noqa: BLE001 - any failure is a broken example
        pytest.fail(
            f"{source}:{line_no}: catalog entry {name!r} does not instantiate.\n"
            f"Mark it with '{SKIP_MARKER}' if it is intentionally partial.\n{exc}"
        )


INCLUDED_PAGE = """
Some text.

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/static_per_key/catalog.yml"
```
"""


def test_included_yaml_block_is_accepted():
    """A block that includes an existing scenario file is accepted, also with a line range or a section."""
    assert unincluded_yaml_blocks(INCLUDED_PAGE) == []
    ranged = INCLUDED_PAGE.replace('catalog.yml"', 'catalog.yml:1:9"')
    assert unincluded_yaml_blocks(ranged) == []
    section = INCLUDED_PAGE.replace("static_per_key/catalog.yml", "range_runs/dagster.yml:range_runs")
    assert unincluded_yaml_blocks(section) == []


def test_snippet_to_a_missing_section_is_reported():
    page = INCLUDED_PAGE.replace("static_per_key/catalog.yml", "range_runs/dagster.yml:no_section")
    assert unincluded_yaml_blocks(page) == [
        "line 4: tests/scenarios/partitions/range_runs/dagster.yml has no section 'no_section'"
    ]


def test_inline_yaml_block_is_reported():
    """A block typed inline, or a snippet line next to typed lines, is reported."""
    inline = "```yaml\nraw:\n  type: pandas.CSVDataset\n```\n"
    mixed = INCLUDED_PAGE.replace("```yaml", "```yaml\nextra: 1", 1)
    assert unincluded_yaml_blocks(inline) == ["line 1: the block is typed inline, not included with one snippet line"]
    assert len(unincluded_yaml_blocks(mixed)) == 1


def test_snippet_to_missing_or_outside_file_is_reported():
    """A snippet line to a file that does not exist, or outside the scenario folders, is reported."""
    missing = INCLUDED_PAGE.replace("static_per_key", "no_such_folder")
    outside = INCLUDED_PAGE.replace(
        "tests/scenarios/partitions/static_per_key/catalog.yml", "src/kedro_dagster/templates/dagster.yml"
    )
    assert unincluded_yaml_blocks(missing) == [
        "line 4: tests/scenarios/partitions/no_such_folder/catalog.yml does not exist"
    ]
    assert unincluded_yaml_blocks(outside) == [
        "line 4: src/kedro_dagster/templates/dagster.yml is not under tests/scenarios/partitions/"
    ]


def test_partitions_how_to_includes_every_yaml_block():
    """Every YAML block of the partitions how-to is included from a scenario folder, and there is at least one."""
    page = (REPO_ROOT / "docs" / "pages" / "how-to" / "use-partitions.md").read_text(encoding="utf-8")
    assert "```yaml" in page
    assert unincluded_yaml_blocks(page) == []
