"""Tests what the deploy script refuses before it touches a server.

Everything checked here fails on the operator's machine, so a deploy with
a placeholder secret or development settings never reaches production.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
DEPLOY = SCRIPTS / "deploy.sh"

COMPLETE = "ENVIRONMENT=production\nSECRET_KEY=generated-elsewhere\n"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project with the deploy script, assembled, and complete settings."""
    (tmp_path / "scripts").mkdir()
    shutil.copy2(DEPLOY, tmp_path / "scripts" / "deploy.sh")
    shutil.copy2(SCRIPTS / "remote.sh", tmp_path / "scripts" / "remote.sh")
    (tmp_path / "containers").mkdir()
    (tmp_path / ".env.production").write_text(COMPLETE)
    return tmp_path


def _deploy(project: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the copied deploy script inside the project.

    Args:
        project: The project directory holding the script.
        *arguments: Passed to the script as they are.

    Returns:
        The finished process.
    """
    return subprocess.run(
        ["bash", str(project / "scripts" / "deploy.sh"), *arguments],
        capture_output=True,
        text=True,
        cwd=project,
        timeout=30,
    )


# Stands in for the server's `docker`. A throwaway container reads its input to
# the end, as a real one may, so a command that leaves it open swallows the rest
# of the deploy and the steps after it go missing here too.
DOCKER_STUB = """#!/bin/sh
echo "docker $*" >> "$CALLS"
case "$*" in *" run "*) cat >/dev/null ;; esac
case "$*" in *"$FAILING"*) exit 1 ;; esac
"""

BACKUP_STUB = """#!/bin/sh
cat >/dev/null
echo backup >> "$CALLS"
[ "$FAILING" != backup ]
"""

# Runs the server's side of the deploy here, in a directory of its own. The
# first five arguments are the port, the timeout and the target.
SSH_STUB = """#!/bin/sh
shift 5
cd "$SERVER" && exec bash -c "$*"
"""


def _deploy_to_a_stubbed_server(
    project: Path, *options: str, failing: str = "nothing"
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Deploy to a directory that stands in for the server.

    Args:
        project: The project directory holding the script.
        *options: Passed to the script after the target and the address.
        failing: Part of the `docker` command that fails, or `backup`.

    Returns:
        The finished process and the commands the server ran, one per line.
    """
    slug = re.search(r'^REMOTE_DIRECTORY="(.+)"$', DEPLOY.read_text(), re.MULTILINE)
    assert slug is not None
    server = project / "server"
    remote = server / slug.group(1)
    (remote / "scripts").mkdir(parents=True)
    (remote / ".env").write_text(COMPLETE)
    (remote / "scripts" / "backup.sh").write_text(BACKUP_STUB)
    (remote / "scripts" / "releases.sh").write_text("exit 0\n")
    (project / "docker-compose.yml").write_text("include: []\n")

    programs = project / "bin"
    programs.mkdir()
    for name, body in {
        "ssh": SSH_STUB,
        "docker": DOCKER_STUB,
        "rsync": "#!/bin/sh\n",
        "curl": "#!/bin/sh\n",
    }.items():
        (programs / name).write_text(body)
        (programs / name).chmod(0o755)

    calls = project / "calls"
    result = subprocess.run(
        [
            "bash",
            str(project / "scripts" / "deploy.sh"),
            "deploy@server.example",
            "api.example.com",
            *options,
        ],
        capture_output=True,
        text=True,
        cwd=project,
        timeout=30,
        env={
            **os.environ,
            "PATH": f"{programs}:{os.environ['PATH']}",
            "SERVER": str(server),
            "CALLS": str(calls),
            "FAILING": failing,
        },
    )
    return result, calls.read_text()


class TestDatabaseOnDeploy:
    """The database is dumped and migrated before the new release starts."""

    def test_the_release_starts_after_the_dump_and_the_migrations(
        self, project: Path
    ) -> None:
        """New code never serves on the old schema, and a dump precedes the change."""
        result, calls = _deploy_to_a_stubbed_server(project)
        assert result.returncode == 0, result.stderr
        database = calls.index("--wait-timeout 300 postgresql")
        backup = calls.index("backup\n")
        migrate = calls.index("alembic upgrade head")
        start = calls.index("up -d --remove-orphans")
        assert database < backup < migrate < start

    @pytest.mark.parametrize("failing", ["backup", "alembic upgrade head"])
    def test_a_failure_leaves_the_running_release_alone(
        self, project: Path, failing: str
    ) -> None:
        """Without a dump nothing is migrated, without the schema nothing starts."""
        result, calls = _deploy_to_a_stubbed_server(project, failing=failing)
        assert result.returncode != 0
        assert failing in calls
        assert "up -d --remove-orphans" not in calls
        if failing == "backup":
            assert "alembic" not in calls


class TestAdditionalDatabaseOnDeploy:
    """The database requests are routed to gets the schema the release expects."""

    ADDITIONAL = "-e POSTGRESQL_DATABASE=archive app alembic upgrade head"

    def test_it_is_migrated_after_the_main_one_before_the_release(
        self, project: Path
    ) -> None:
        """New code would otherwise fail on every request routed to it."""
        (project / ".env.production").write_text(
            COMPLETE + 'POSTGRESQL_ADDITIONAL_DATABASE="archive"\n'
        )
        result, calls = _deploy_to_a_stubbed_server(project)
        assert result.returncode == 0, result.stderr
        main = calls.index("-T app alembic upgrade head")
        additional = calls.index(self.ADDITIONAL)
        assert main < additional < calls.index("up -d --remove-orphans")

    def test_a_failure_leaves_the_running_release_alone(self, project: Path) -> None:
        """A half migrated pair of databases must not get the new code."""
        (project / ".env.production").write_text(
            COMPLETE + "POSTGRESQL_ADDITIONAL_DATABASE=archive\n"
        )
        result, calls = _deploy_to_a_stubbed_server(project, failing=self.ADDITIONAL)
        assert result.returncode != 0
        assert self.ADDITIONAL in calls
        assert "up -d --remove-orphans" not in calls

    @pytest.mark.parametrize("setting", ["", "POSTGRESQL_ADDITIONAL_DATABASE=\n"])
    def test_without_one_only_the_main_database_is_migrated(
        self, project: Path, setting: str
    ) -> None:
        """An empty name would migrate whatever the driver falls back to."""
        (project / ".env.production").write_text(COMPLETE + setting)
        result, calls = _deploy_to_a_stubbed_server(project)
        assert result.returncode == 0, result.stderr
        assert calls.count("alembic upgrade head") == 1

    def test_a_name_that_could_run_as_a_command_is_refused(self, project: Path) -> None:
        """The name becomes part of the script the server runs."""
        (project / ".env.production").write_text(
            COMPLETE + "POSTGRESQL_ADDITIONAL_DATABASE=$(reboot)\n"
        )
        result = _deploy(project, "deploy@server.example", "app.example.com")
        assert result.returncode == 1
        assert "POSTGRESQL_ADDITIONAL_DATABASE" in result.stderr


class TestFirstDeploy:
    """The system tenant and the first superuser are created when asked for."""

    def test_seeding_runs_between_the_migrations_and_the_release(
        self, project: Path
    ) -> None:
        """The tables exist by then, and the first request finds a tenant."""
        result, calls = _deploy_to_a_stubbed_server(project, "--seed")
        assert result.returncode == 0, result.stderr
        migrate = calls.index("alembic upgrade head")
        seed = calls.index("python -m app.initial_data")
        start = calls.index("up -d --remove-orphans")
        assert migrate < seed < start

    def test_an_ordinary_deploy_never_touches_accounts(self, project: Path) -> None:
        """A superuser somebody removed does not come back with a release."""
        result, calls = _deploy_to_a_stubbed_server(project)
        assert result.returncode == 0, result.stderr
        assert "app.initial_data" not in calls

    def test_a_failed_seed_starts_nothing(self, project: Path) -> None:
        """A server without its tenant would come up healthy and broken."""
        result, calls = _deploy_to_a_stubbed_server(
            project, "--seed", failing="app.initial_data"
        )
        assert result.returncode != 0
        assert "app.initial_data" in calls
        assert "up -d --remove-orphans" not in calls


class TestDeployScript:
    """Mistakes stop the deploy on this machine."""

    def test_the_script_is_executable(self) -> None:
        """Copier does not preserve a mode the template never had."""
        assert DEPLOY.stat().st_mode & 0o111, f"{DEPLOY} is not executable"

    def test_a_missing_address_shows_the_usage(self, project: Path) -> None:
        """Both the server and the address are required."""
        result = _deploy(project, "deploy@server.example")
        assert result.returncode == 2
        assert "Usage" in result.stderr

    @pytest.mark.parametrize(
        "address", ["Example.com", "example", "example.com/api", "a b.com"]
    )
    def test_an_address_that_is_neither_is_refused(
        self, project: Path, address: str
    ) -> None:
        """A malformed domain would become a router rule and a certificate request."""
        result = _deploy(project, "deploy@server.example", address)
        assert result.returncode == 1
        assert "neither a lowercase domain nor an IP address" in result.stderr

    def test_placeholders_are_named_without_their_values(self, project: Path) -> None:
        """The error lists keys only, settings can hold real secrets."""
        (project / ".env.production").write_text(
            COMPLETE + "POSTGRESQL_PASSWORD=your-postgresql-password\n"
        )
        result = _deploy(project, "deploy@server.example", "app.example.com")
        assert result.returncode == 1
        assert "POSTGRESQL_PASSWORD" in result.stderr
        assert "your-postgresql-password" not in result.stderr

    def test_development_settings_are_refused(self, project: Path) -> None:
        """A production server running in local mode exposes debug behaviour."""
        (project / ".env.production").write_text("ENVIRONMENT=local\n")
        result = _deploy(project, "deploy@server.example", "app.example.com")
        assert result.returncode == 1
        assert "set it to production" in result.stderr

    @pytest.mark.skipif(shutil.which("rsync") is None, reason="needs rsync")
    def test_the_servers_certificates_survive_a_deploy_without_them(
        self, tmp_path: Path
    ) -> None:
        """A checkout from the GitHub workflow has no git ignored certificates.

        `--delete` used to remove the server's, and the broker's bind mounts
        became directories the next time it was recreated. The script's own
        filters are run here against a server that has them.
        """
        filters = [
            f"--{kind}={rule}"
            for kind, rule in re.findall(
                r"--(exclude|filter)='([^']+)'", DEPLOY.read_text()
            )
        ]
        source, server = tmp_path / "source", tmp_path / "server"
        (source / "config").mkdir(parents=True)
        (server / "config").mkdir(parents=True)
        (source / "app.py").write_text("")
        for name in ("server.pem", "server.key", "server.crt", "ca_key.pem"):
            (server / "config" / name).write_text("kept")
        (server / "stale.txt").write_text("")

        subprocess.run(
            ["rsync", "-a", "--delete", *filters, f"{source}/", f"{server}/"],
            check=True,
            timeout=30,
        )

        assert (server / "config" / "server.pem").exists()
        assert (server / "config" / "server.key").exists()
        assert (server / "config" / "server.crt").exists()
        # The CA key is deleted on purpose, nothing at runtime reads it.
        assert not (server / "config" / "ca_key.pem").exists()
        assert not (server / "stale.txt").exists()

    def test_missing_settings_are_refused(self, project: Path) -> None:
        """The local `.env` is never shipped in place of production settings."""
        (project / ".env.production").unlink()
        result = _deploy(project, "deploy@server.example", "app.example.com")
        assert result.returncode == 1
        assert "No .env.production" in result.stderr
