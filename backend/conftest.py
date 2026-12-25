"""Pytest hooks that must be registered before collection starts."""

import os


def pytest_xdist_auto_num_workers(config) -> int:
    """Pick the worker count for `-n auto`; 0 runs in this process.

    Starting workers costs several seconds because each one imports the app, so
    runs that name a file or a single test stay serial. Pass `-n <count>` to
    override either way.
    """
    if config.getoption("usepdb"):
        return 0
    if any("::" in arg or arg.endswith(".py") for arg in config.args):
        return 0
    return min(4, os.cpu_count() or 1)
