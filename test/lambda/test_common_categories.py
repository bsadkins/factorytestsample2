import pytest

from common.categories import (
    LIFECYCLE_CATEGORIES,
    RCA_CATEGORIES,
    UNCLASSIFIED,
    format_category_list,
    normalise_category,
)


def test_taxonomies_match_the_brief():
    assert list(RCA_CATEGORIES) == [
        "Customer Question",
        "Limit reached",
        "Development Issue",
        "Customer Release",
        "Lack Monitoring",
        "Customer Dependency",
        "Throttling",
        "Feature Request",
        "Exceeding Capability",
        "Security Issue",
        "Transient Issues",
        "ICE Error",
        "Service Event",
        "AWS Release",
        "AWS Single Component Failure",
        "Upgrade Management",
    ]
    assert list(LIFECYCLE_CATEGORIES) == [
        "Anomaly Detection",
        "Alarming",
        "AB Testing",
        "Architecture",
        "Backup/DR",
        "CICD",
        "Code Review",
        "Dependency Mapping",
        "Event Management",
        "Load Testing",
        "Logging",
        "Monitoring",
        "Performance Benchmarking",
        "Resilience",
        "Run Books",
        "Training",
        "Fault Injection and GameDay",
        "Ops Reviews",
        "Tracing",
        "Risk Evaluation",
    ]
    assert UNCLASSIFIED not in RCA_CATEGORIES
    assert UNCLASSIFIED not in LIFECYCLE_CATEGORIES
    assert all(definition.strip() for definition in [*RCA_CATEGORIES.values(), *LIFECYCLE_CATEGORIES.values()])


def test_format_category_list():
    rendered = format_category_list(RCA_CATEGORIES)
    lines = rendered.splitlines()
    assert len(lines) == len(RCA_CATEGORIES)
    assert lines[0] == f"- Customer Question: {RCA_CATEGORIES['Customer Question']}"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Throttling", "Throttling"),
        ("  throttling  ", "Throttling"),
        ('"Lack Monitoring"', "Lack Monitoring"),
        ("`ice error`", "ICE Error"),
        ("LIMIT REACHED", "Limit reached"),
        ("Throttling.", None),
        ("Throttle", None),
        ("", None),
        (None, None),
        (42, None),
        (UNCLASSIFIED, None),
    ],
)
def test_normalise_rca_category(value, expected):
    assert normalise_category(value, RCA_CATEGORIES) == expected


def test_normalise_lifecycle_category():
    assert normalise_category("backup/dr", LIFECYCLE_CATEGORIES) == "Backup/DR"
    assert normalise_category("Fault injection and gameday", LIFECYCLE_CATEGORIES) == "Fault Injection and GameDay"
    assert normalise_category("Throttling", LIFECYCLE_CATEGORIES) is None
