"""Fixture repos, recorded reports and hidden tests under tests/data are data: never
collected, also not by ``pytest tests/data``."""

collect_ignore_glob = ["data/*"]
