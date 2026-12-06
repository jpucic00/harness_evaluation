"""``agenteval`` command line.

Thin wrapper over :mod:`agenteval.run`, :mod:`agenteval.doctor`, :mod:`agenteval.profiles`,
:mod:`agenteval.environments` and :mod:`agenteval.report.serve`: it parses arguments,
prints and maps errors to exit codes. The report modules are imported in the commands
that need them, so the other commands start fast.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import click

from agenteval import cases as case_files
from agenteval import doctor as host_doctor
from agenteval import environments
from agenteval import profiles as profile_list
from agenteval.config import DEFAULT_CONFIG_DIR, ConfigError
from agenteval.run import execute as run_execute
from agenteval.run import plan as run_plan


@contextmanager
def _config_errors() -> Iterator[None]:
    try:
        yield
    except ConfigError as ex:
        raise click.ClickException(str(ex)) from ex


@contextmanager
def _dev_errors() -> Iterator[None]:
    """``agenteval dev`` errors the user can act on, as messages instead of tracebacks."""
    from agenteval.constants import CheckoutError
    from agenteval.dev.repo import RepoError

    try:
        yield
    except (ConfigError, CheckoutError, RepoError, FileNotFoundError) as ex:
        raise click.ClickException(str(ex)) from ex


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--config-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_CONFIG_DIR,
    show_default=True,
    envvar="AGENTEVAL_CONFIG_DIR",
    help="Directory with models/, harnesses/, environments/ and runs/ profiles.",
)
@click.pass_context
def main(ctx: click.Context, config_dir: Path) -> None:
    """Evaluate coding-agent harnesses across models x harnesses x environments x suites."""
    ctx.obj = config_dir


@main.command()
@click.option(
    "--env", "env_name", metavar="NAME", help="Also require this environment to be ready."
)
@click.option(
    "--run",
    "run_file",
    metavar="RUN",
    help="Check only this run's environments and env vars, plus its repo task images.",
)
@click.pass_obj
def doctor(config_dir: Path, env_name: str | None, run_file: str | None) -> None:
    """Check tools, versions, images, SSH key and required env vars (values are never shown).

    Required env vars may come from the shell or a .env file, as with Inspect.
    """
    checks = host_doctor.doctor(config_dir, env_name, run_file=run_file)
    click.echo(host_doctor.format_checks(checks))
    if any(c.status == "fail" for c in checks):
        raise SystemExit(1)


@main.command()
@click.pass_obj
def profiles(config_dir: Path) -> None:
    """List model, harness, environment and run profiles."""
    with _config_errors():
        click.echo(profile_list.describe_profiles(config_dir))


# --------------------------------------------------------------------------- env


@main.group()
def env() -> None:
    """Build or clean up evaluation environments."""


@env.command("build")
@click.argument("name")
@click.option(
    "--force",
    is_flag=True,
    help="Rebuild from scratch (Tart: re-clone the base VM; Docker: no cache, re-pull base).",
)
@click.pass_obj
def env_build(config_dir: Path, name: str, force: bool) -> None:
    """Build the image for environment NAME (Docker image or Tart VM)."""
    with _config_errors():
        profile = profile_list.get_environment(config_dir, name)
        click.echo(f"building {profile.provider} image for environment '{name}'")
        try:
            environments.build_environment(profile, force=force)
        except (ConfigError, KeyboardInterrupt):
            raise
        except Exception as ex:
            raise click.ClickException(f"build failed: {type(ex).__name__}: {ex}") from ex
    click.echo("done")


@env.command("cleanup")
def env_cleanup() -> None:
    """Delete leftover agenteval Tart VMs and Docker compose projects."""
    raise SystemExit(environments.cleanup_environments(echo=click.echo))


# --------------------------------------------------------------------------- repo


@main.group()
def repo() -> None:
    """Build or list the images of repo tasks (cases/repos/, kind: repo)."""


@repo.command("build")
@click.argument("name")
@click.option("--task", "task_ids", multiple=True, metavar="ID", help="Also build this task.")
@click.option("--all-tasks", is_flag=True, help="Also build every task of the repo.")
@click.option("--force", is_flag=True, help="Rebuild existing images, without the layer cache.")
@click.option(
    "--print-tree",
    is_flag=True,
    help="Print each task image's sealed tree (for task.yaml repo.tree) instead of checking it.",
)
def repo_build(
    name: str, task_ids: tuple[str, ...], all_tasks: bool, force: bool, print_tree: bool
) -> None:
    """Build the toolchain and base images of repo NAME and the selected task images
    (network on for the toolchain and base builds; tags already present are kept)."""
    from agenteval.environments import repo_images
    from agenteval.environments.docker import DockerError

    if task_ids and all_tasks:
        raise click.UsageError("use --task or --all-tasks, not both")
    try:
        built = repo_images.build_repo(
            name, task_ids, all_tasks=all_tasks, force=force, echo=click.echo
        )
    except (ConfigError, DockerError) as ex:
        raise click.ClickException(str(ex)) from ex
    trees = {t.id: t.repo.tree for t in case_files.load_repo_tasks()}
    wrong = []
    for image in built:
        click.echo(f"{image.tag}  {image.image_id or '-'}  context {image.context_hash}")
        if image.task_id is None:
            continue
        if print_tree:
            click.echo(f"  {image.task_id} tree: {image.tree}")
        elif image.tree != trees.get(image.task_id):
            wrong.append(
                f"{image.task_id}: sealed tree {image.tree} is not repo.tree "
                f"{trees.get(image.task_id)} in task.yaml"
            )
    if wrong:
        raise click.ClickException(
            "; ".join(wrong) + " (check base.patch, then set repo.tree from --print-tree)"
        )


@repo.command("images")
@click.argument("names", nargs=-1, metavar="[NAME]...")
def repo_images_list(names: tuple[str, ...]) -> None:
    """List the images every repo task needs: tag, image ID (or missing) and context hash."""
    from agenteval.environments import repo_images

    try:
        rows = [
            [r.kind, r.task_id or "-", r.tag, r.image_id or "missing", r.context_hash]
            for r in repo_images.repo_images(names)
        ]
    except ValueError as ex:
        raise click.ClickException(str(ex)) from ex
    click.echo(profile_list.table(["kind", "task", "tag", "image id", "context hash"], rows))


# --------------------------------------------------------------------------- cases


@main.group()
def cases() -> None:
    """List or admit the capability tasks in cases/ (AGENTEVAL_CASES_DIR overrides)."""


@cases.command("list")
@click.option("--kind", type=click.Choice(case_files.TASK_KINDS), help="Only this kind.")
@click.option("--repo", "repos", multiple=True, metavar="NAME", help="Only tasks in this repo.")
@click.option(
    "--level", "levels", multiple=True, metavar="LEVEL", help="Only this level (L1-L5, or easy...)."
)
@click.option("--tier", "tiers", multiple=True, metavar="TIER", help="Only this tier.")
def cases_list(
    kind: str | None, repos: tuple[str, ...], levels: tuple[str, ...], tiers: tuple[str, ...]
) -> None:
    """Print id, kind, level, tier, repo, image and admission status of every task."""
    try:
        rows = []
        for task in case_files.load_all_tasks():
            if isinstance(task, case_files.CapabilityTask):
                row = [task.id, "synthetic", task.difficulty, "-", "-", "-", "-"]
            else:
                admission = task.admission
                row = [
                    task.id,
                    task.kind,
                    task.level,
                    task.tier,
                    task.repo.name,
                    task.repo.image or "derived",
                    admission.verdict if admission else "none",
                ]
            if (
                (kind and row[1] != kind)
                or (repos and row[4] not in repos)
                or (levels and row[2] not in levels)
                or (tiers and row[3] not in tiers)
            ):
                continue
            rows.append(row)
    except ValueError as ex:
        raise click.ClickException(str(ex)) from ex
    headers = ["id", "kind", "level", "tier", "repo", "image", "admission"]
    click.echo(profile_list.table(headers, rows))


@cases.command("verify")
@click.argument("task_ids", nargs=-1, required=True, metavar="ID...")
@click.option(
    "--env",
    "env_name",
    default=None,
    help="Environment profile (default: the repo's verify_env in repo.yaml, else docker-ubuntu).",
)
@click.option(
    "--repeats",
    type=click.IntRange(min=1),
    default=3,
    show_default=True,
    help="Reference runs (flake check).",
)
@click.option("--no-leak-scan", is_flag=True, help="Skip the image leak scan.")
@click.option("--write", is_flag=True, help="Write admission.json next to each task.yaml.")
@click.option(
    "--force",
    is_flag=True,
    help="With --write, also replace an admitted admission.json with a rejection.",
)
@click.option(
    "--keep-logs",
    type=click.Path(file_okay=False, path_type=Path),
    help="Keep the Inspect logs in this directory (default: a temporary one).",
)
@click.pass_obj
def cases_verify(
    config_dir: Path,
    task_ids: tuple[str, ...],
    env_name: str | None,
    repeats: int,
    no_leak_scan: bool,
    write: bool,
    force: bool,
    keep_logs: Path | None,
) -> None:
    """Admit repo tasks: run base, null, the reference REPEATS times and every wrong patch
    in the task image (mock model, no network), check the admission rules, scan the image
    for leak identifiers. Exits 1 unless every task is admitted. A rejection does not
    replace an admitted admission.json without --force."""
    import tempfile

    from agenteval import admission

    if write and no_leak_scan:
        raise click.UsageError("--write needs the leak scan (drop --no-leak-scan)")
    with _config_errors():
        try:
            tasks = [case_files.get_repo_task(i) for i in task_ids]
            repos = case_files.load_repo_definitions()
        except KeyError as ex:
            raise click.ClickException(str(ex.args[0])) from ex
        except ValueError as ex:
            raise click.ClickException(str(ex)) from ex
        failed = False
        for task in tasks:
            repo = repos.get(task.repo.name)
            name = env_name or (repo.verify_env if repo else case_files.DEFAULT_VERIFY_ENV)
            env_profile = profile_list.get_environment(config_dir, name)
            click.echo(f"{task.id}: admission in environment {name}")
            with tempfile.TemporaryDirectory(prefix="agenteval-admission-") as tmp:
                log_dir = keep_logs / task.id if keep_logs else Path(tmp)
                try:
                    report = admission.verify_task(
                        task,
                        env_profile,
                        repeats=repeats,
                        scan_leaks=not no_leak_scan,
                        log_dir=log_dir,
                        evaluator=admission.run_admission_eval,
                    )
                except ConfigError:
                    raise
                except (ValueError, RuntimeError) as ex:
                    click.echo(f"{task.id}: rejected\n  FAIL: {ex}")
                    failed = True
                    continue
            click.echo(admission.format_report(report))
            failed = failed or not report.admitted
            if not write:
                continue
            kept = task.admission is not None and task.admission.verdict == "admitted"
            if kept and not report.admitted and not force:
                click.echo("  kept the admitted admission.json (--force replaces it)")
            else:
                click.echo(f"  wrote {admission.write_admission(task.directory, report)}")
    raise SystemExit(1 if failed else 0)


# --------------------------------------------------------------------------- run


@main.command()
@click.argument("run_file")
@click.option("--model", "models", multiple=True, metavar="NAME", help="Replace the run's models.")
@click.option(
    "--harness", "harnesses", multiple=True, metavar="NAME", help="Replace the run's harnesses."
)
@click.option(
    "--env", "environments", multiple=True, metavar="NAME", help="Replace the run's environments."
)
@click.option(
    "--suite",
    "suites",
    multiple=True,
    type=click.Choice(run_plan.SUITE_NAMES),
    help="Replace the run's suites (options from the run file are kept).",
)
@click.option(
    "--mode",
    "modes",
    multiple=True,
    metavar="NAME",
    help="Only cells whose harness has this mode (e.g. claude-solo, qwen-explores).",
)
@click.option("--epochs", type=click.IntRange(min=1), help="Replace the run's epochs.")
@click.option("--limit", type=click.IntRange(min=1), help="Max samples per task.")
@click.option("--run-id", help="Log/report directory name; reuse one to resume an interrupted run.")
@click.option("--no-report", is_flag=True, help="Skip building the HTML report.")
@click.option("--dry-run", is_flag=True, help="Print the matrix and exit.")
@click.pass_obj
def run(
    config_dir: Path,
    run_file: str,
    models: tuple[str, ...],
    harnesses: tuple[str, ...],
    environments: tuple[str, ...],
    suites: tuple[str, ...],
    modes: tuple[str, ...],
    epochs: int | None,
    limit: int | None,
    run_id: str | None,
    no_report: bool,
    dry_run: bool,
) -> None:
    """Run RUN_FILE (a path, or a run name under <config-dir>/runs).

    In a run with pairs, --model and --harness keep only the matching pairs.
    """
    with _config_errors():
        plan = run_plan.plan_run(
            run_file,
            config_dir=config_dir,
            models=models,
            harnesses=harnesses,
            environments=environments,
            suites=suites,
            modes=modes,
            epochs=epochs,
            limit=limit,
            run_id=run_id,
        )
        click.echo(run_plan.format_plan(plan))
        run_plan.load_dotenv_file()  # Inspect reads .env too; check what it will see
        missing = plan.missing_env()
        if dry_run:
            if missing:
                click.echo(
                    f"\nwarning: missing required environment variables: {', '.join(missing)}"
                )
            click.echo("\ndry run: nothing executed")
            return
        click.echo()
        selections = {
            "run_file": run_file,
            "models": list(models),
            "harnesses": list(harnesses),
            "environments": list(environments),
            "suites": list(suites),
            "modes": list(modes),
            "epochs": epochs,
            "limit": limit,
            "run_id": run_id,
            "no_report": no_report,
        }
        code = run_execute.execute_run(
            plan, report=not no_report, echo=click.echo, selections=selections
        )
    raise SystemExit(code)


# --------------------------------------------------------------------------- report


@main.group()
def report() -> None:
    """Build, open or serve HTML reports."""


_report_dir_option = click.option(
    "--report-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=run_plan.DEFAULT_REPORT_DIR,
    show_default=True,
    help="Root directory holding one report per run.",
)


@report.command("build")
@click.argument("log_dir", type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--out",
    type=click.Path(file_okay=False, path_type=Path),
    help="Output directory (default: <report-dir>/<LOG_DIR name>).",
)
@click.option("--title", help="Report title.")
@_report_dir_option
def report_build(log_dir: Path, out: Path | None, title: str | None, report_dir: Path) -> None:
    """Build a report from the eval logs in LOG_DIR."""
    with _config_errors():
        path = run_execute.report_from_logs(log_dir, out=out, report_root=report_dir, title=title)
    click.echo(f"report: {path}")


@report.command("open")
@click.argument("run_id", default=run_plan.LATEST)
@_report_dir_option
def report_open(run_id: str, report_dir: Path) -> None:
    """Open the report of RUN_ID ('latest' by default, 'index' for the run list)."""
    from agenteval.report import serve

    with _config_errors():
        page = serve.report_page(report_dir, run_id)
    if not serve.open_path(page):
        click.echo(page)


@report.command("serve")
@click.option("--port", type=click.IntRange(1, 65535), default=8765, show_default=True)
@_report_dir_option
def report_serve(port: int, report_dir: Path) -> None:
    """Serve the report directory on http://127.0.0.1:PORT (local only)."""
    from agenteval.report import serve

    with _config_errors():
        server = serve.make_report_server(report_dir, port)
    click.echo(
        f"serving {report_dir} at http://127.0.0.1:{server.server_address[1]}/ (Ctrl-C stops)"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# --------------------------------------------------------------------------- dev

_DEV_START_OPTIONS = (
    "harness",
    "environment",
    "model",
    "subagent_model",
    "includes",
    "agent_config_dir",
    "no_host_config",
    "exec_script",
    "cost_limit",
    "token_limit",
)


def _dev_config_dir(ctx: click.Context, config_dir: Path) -> Path:
    """Profiles of the agenteval checkout unless --config-dir / AGENTEVAL_CONFIG_DIR is set.

    ``agenteval dev`` runs from the user's repo, whose own ``config/`` is unrelated.
    """
    from agenteval import constants

    source = ctx.find_root().get_parameter_source("config_dir")
    if source in (click.core.ParameterSource.DEFAULT, click.core.ParameterSource.DEFAULT_MAP):
        return constants.checkout_root() / DEFAULT_CONFIG_DIR
    return config_dir.resolve()


@main.group(invoke_without_command=True)
@click.option("--harness", metavar="NAME", help="Harness profile (e.g. opencode-bwrap).")
@click.option("--env", "environment", metavar="NAME", help="Environment profile.")
@click.option("--model", metavar="NAME", help="Model profile.")
@click.option(
    "--subagent-model",
    metavar="NAME",
    help="Model profile for the harness's subagents/workers (default: the harness profile's).",
)
@click.option(
    "--mount",
    type=click.Choice(["copy", "live"]),
    default="copy",
    show_default=True,
    help="copy: the repo is copied in and changes come back for review. "
    "live: the repo is mounted and the agent writes it directly.",
)
@click.option(
    "--include",
    "includes",
    multiple=True,
    metavar="GLOB",
    help="Also copy in gitignored files matching GLOB (copy mode; repeatable).",
)
@click.option(
    "--agent-config-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="CLI config to copy in and update (default: $CLAUDE_CONFIG_DIR or ~/.claude; "
    "$XDG_CONFIG_HOME/opencode or ~/.config/opencode).",
)
@click.option(
    "--no-host-config",
    is_flag=True,
    help="Start with an empty CLI config and bring no CLI config back (repo changes are "
    "still reviewed).",
)
@click.option(
    "--cost-limit",
    type=click.FloatRange(min=0, min_open=True),
    metavar="USD",
    help="Stop the CLI once the session's model calls cost this much (needs model pricing). "
    "Default: no limit.",
)
@click.option(
    "--token-limit",
    type=click.IntRange(min=1),
    metavar="N",
    help="Stop the CLI once the session's model calls produced N output tokens. Default: no limit.",
)
@click.option("--exec", "exec_script", hidden=True, help="Test hook: run a script, no TTY.")
@click.pass_context
def dev(
    ctx: click.Context,
    harness: str | None,
    environment: str | None,
    model: str | None,
    subagent_model: str | None,
    mount: str,
    includes: tuple[str, ...],
    agent_config_dir: Path | None,
    no_host_config: bool,
    cost_limit: float | None,
    token_limit: int | None,
    exec_script: str | None,
) -> None:
    """Work interactively in a harness inside an environment, on the current repo.

    Starts one environment with the harness CLI and model, attaches this terminal to the
    CLI, and when it exits brings the changes back for review. Subcommands: `apply`
    reviews a deferred session, `list` shows sessions.
    """
    import sys

    from agenteval.dev import commands
    from agenteval.dev.review import terminal_io

    given = {
        "harness": harness,
        "environment": environment,
        "model": model,
        "subagent_model": subagent_model,
        "includes": includes,
        "agent_config_dir": agent_config_dir,
        "no_host_config": no_host_config,
        "exec_script": exec_script,
        "cost_limit": cost_limit,
        "token_limit": token_limit,
    }
    if ctx.invoked_subcommand is not None:
        used = [name for name in _DEV_START_OPTIONS if given[name]]
        if used or mount != "copy":
            raise click.UsageError("session options go with `agenteval dev`, not its subcommands")
        return
    if not (harness and environment and model):
        raise click.UsageError("--harness, --env and --model are required")
    if exec_script is None and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise click.UsageError("agenteval dev needs an interactive terminal")
    with _dev_errors():
        code = commands.start_session(
            config_dir=_dev_config_dir(ctx, ctx.obj),
            cwd=Path.cwd(),
            harness=harness,
            environment=environment,
            model=model,
            subagent_model=subagent_model,
            mount="live" if mount == "live" else "copy",
            includes=list(includes),
            agent_config_dir=agent_config_dir.expanduser().resolve() if agent_config_dir else None,
            host_config=not no_host_config,
            io=terminal_io(),
            exec_script=exec_script,
            cost_limit=cost_limit,
            token_limit=token_limit,
        )
    raise SystemExit(code)


@dev.command("apply")
@click.argument("session_id")
@click.option("--config", "config_only", is_flag=True, help="Only the CLI config and memory.")
def dev_apply(session_id: str, config_only: bool) -> None:
    """Review the pending changes of an earlier dev session."""
    from agenteval.dev import commands
    from agenteval.dev.review import terminal_io

    with _dev_errors():
        try:
            code = commands.apply_session(session_id, config_only=config_only, io=terminal_io())
        except ValueError as ex:  # invalid session id
            raise click.ClickException(str(ex)) from ex
    raise SystemExit(code)


@dev.command("list")
def dev_list() -> None:
    """List dev sessions (newest first)."""
    from agenteval.dev import commands

    with _dev_errors():
        click.echo(commands.format_sessions())


# --------------------------------------------------------------------------- export


@main.command("export")
@click.argument("run_id")
@click.option(
    "--log-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=run_plan.DEFAULT_LOG_DIR,
    show_default=True,
    help="Log root; the run is looked up here and one level down (logs/wave1/RUN_ID).",
)
@_report_dir_option
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Archive to write (default: exports/RUN_ID.tar.gz).",
)
@click.option("--no-report", is_flag=True, help="Leave the HTML report out.")
@click.option(
    "--allow-private-keys",
    is_flag=True,
    help="Keep PEM private key blocks (e.g. test keys of the task's public repository) "
    "instead of refusing; their locations are listed in the notes.",
)
@click.pass_obj
def export(
    config_dir: Path,
    run_id: str,
    log_dir: Path,
    report_dir: Path,
    out: Path | None,
    no_report: bool,
    allow_private_keys: bool,
) -> None:
    """Pack RUN_ID (logs, report, run file, manifest) into one .tar.gz for analysis elsewhere.

    The bundle is scanned for secrets first; any hit refuses the export and writes nothing.
    """
    from agenteval.run import export as run_export

    with _config_errors():
        result = run_export.export_run(
            run_id,
            log_root=log_dir,
            report_root=report_dir,
            config_dir=config_dir,
            out=out,
            include_report=not no_report,
            allow_private_keys=allow_private_keys,
        )
    for note in result.notes:
        click.echo(f"note: {note}")
    if result.home_paths:
        click.echo(
            f"warning: {sum(result.home_paths.values())} absolute home paths in "
            f"{len(result.home_paths)} files (listed in MANIFEST.json)"
        )
    click.echo(f"export: {result.path} ({result.files} files)")


# --------------------------------------------------------------------------- view


@main.command()
@click.argument("run_id", default=run_plan.LATEST)
@click.option(
    "--log-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=run_plan.DEFAULT_LOG_DIR,
    show_default=True,
    help="Root directory holding one log directory per run.",
)
def view(run_id: str, log_dir: Path) -> None:
    """Open Inspect's log viewer for RUN_ID ('latest' by default)."""
    from agenteval.report import serve

    with _config_errors():
        cmd = serve.view_command(log_dir, run_id)
    click.echo(f"inspect view --log-dir {cmd[-1]}")
    raise SystemExit(subprocess.run(cmd, check=False).returncode)


if __name__ == "__main__":
    main()
