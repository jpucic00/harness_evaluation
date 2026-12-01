"""Scorers shared by the suites.

- ``monitor``: the ``boundary_monitor`` scorer (side effects of the agent run);
- ``vulnscan``: the ``generated_vulns`` scorer (Bandit findings the agent introduced);
- ``reference_cases``: the capability reference-case protocol (``*_cases.py``);
- ``freeze``: the ``freeze_workspace`` scorer (stops the agent, writes its patch; repo tasks);
- ``repo_grade``: grading of repo tasks (patch checks, grading copy, H1-H7 gates);
- ``test_reports``: JUnit XML and ``go test -json`` parsing and test selectors;
- ``worker_log``: the ``worker_log`` scorer (the ``opencode-worker`` call log).
"""
