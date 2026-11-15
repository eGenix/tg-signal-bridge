"""Shared pytest configuration."""

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the --run-manual option."""
    parser.addoption(
        "--run-manual",
        action="store_true",
        default=False,
        help="also run tests marked as manual",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip manual tests unless --run-manual is given; apply slow timeouts."""
    run_manual = config.getoption("--run-manual")
    skip_manual = pytest.mark.skip(reason="needs --run-manual")
    for item in items:
        if "manual" in item.keywords and not run_manual:
            item.add_marker(skip_manual)
        if "slow" in item.keywords and item.get_closest_marker("timeout") is None:
            item.add_marker(pytest.mark.timeout(60))


try:
    import xdist.remote

    # setproctitle() calls by xdist confuse some OSes
    xdist.remote.worker_title = lambda title: None
except ImportError:
    pass
