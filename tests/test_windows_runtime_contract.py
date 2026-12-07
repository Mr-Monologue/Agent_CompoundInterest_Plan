from __future__ import annotations

import json
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_windows_installer_uses_hidden_managed_core() -> None:
    installer = (PROJECT_ROOT / "install-windows.ps1").read_text(encoding="utf-8-sig")
    hermes_config = (PROJECT_ROOT / "src/investor_core/hermes_config.py").read_text(
        encoding="utf-8-sig"
    )

    assert "Register-ScheduledTask" in installer
    assert "wscript.exe" in installer
    assert "run-powershell-hidden.vbs" in installer
    assert "-Execute $WScriptExecutable" in installer
    assert "investor_core.hermes_config" in installer
    assert "INVESTOR_CORE_AUTOSTART" in hermes_config
    assert "INVESTOR_CORE_WINDOWS_TASK_NAME" in hermes_config
    assert "Start-ScheduledTask" in installer
    assert "ValueDCAAgentUpdate" in installer
    assert "update-value-dca.ps1" in installer
    assert "-RunOnlyIfNetworkAvailable" in installer
    assert "investor db backup" in installer
    assert "hermes mcp remove" not in installer
    assert '"value-dca-investor", "investor-core-operations"' in installer
    assert "-NoExit" not in installer


def test_windows_hidden_launcher_uses_gui_host_without_a_console() -> None:
    launcher = (PROJECT_ROOT / "runtime/windows/run-powershell-hidden.vbs").read_text(
        encoding="utf-8-sig"
    )

    assert 'CreateObject("WScript.Shell")' in launcher
    assert "shell.Run(command, 0, True)" in launcher
    assert "-NonInteractive" in launcher
    assert "powershell.exe" in launcher


def test_windows_core_runner_is_supervised_and_noninteractive() -> None:
    runner = (PROJECT_ROOT / "runtime/windows/run-investor-core.ps1").read_text(
        encoding="utf-8-sig"
    )

    assert "while ($true)" in runner
    assert ".venv\\Scripts\\investor-core.exe" in runner
    assert "Three fast failures" in runner
    assert "Core executable remained missing" in runner
    assert "*>>" not in runner
    assert "Read-Host" not in runner


def test_windows_runtime_locks_portable_timezone_data() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    assert "tzdata>=2026.3,<2027" in project["project"]["dependencies"]


def test_release_manifest_matches_project_version() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    manifest = json.loads((PROJECT_ROOT / "release-manifest.json").read_text())
    runtime_version = (PROJECT_ROOT / "src/investor_core/version.py").read_text()

    assert manifest["schema_version"] == 1
    assert manifest["channel"] == "stable"
    assert manifest["version"] == project["project"]["version"]
    assert f'__version__ = "{project["project"]["version"]}"' in runtime_version
    assert manifest["database_revision"] == "0047_optional_order_plan"


def test_windows_installer_copies_console_free_hermes_cron_scripts() -> None:
    installer = (PROJECT_ROOT / "install-windows.ps1").read_text(encoding="utf-8-sig")
    runner = (PROJECT_ROOT / "runtime/hermes/_value_dca_runner.py").read_text()
    delivery_helper = (
        PROJECT_ROOT / "runtime/hermes/_value_dca_delivery.py"
    ).read_text()

    assert 'Join-Path $ProfilePath "scripts"' in installer
    assert 'Join-Path $ProjectRoot "runtime\\hermes"' in installer
    assert "${BUSINESS_DATE}" not in "\n".join(
        path.read_text() for path in (PROJECT_ROOT / "cron/script-jobs").glob("*.json")
    )
    assert "http://127.0.0.1:8710" in runner
    assert 'display_text != "[SILENT]"' in runner
    assert "import investor_core" not in delivery_helper
    assert "return platform" in delivery_helper
    assert (
        PROJECT_ROOT / "runtime/hermes/value_dca_review_quality_snapshot.py"
    ).exists()
    assert (
        PROJECT_ROOT / "runtime/hermes/value_dca_research_coverage_audit.py"
    ).exists()
    assert (PROJECT_ROOT / "runtime/hermes/value_dca_weekly_report.py").exists()


def test_release_workflow_publishes_only_from_the_long_lived_release_branch() -> None:
    workflow = (PROJECT_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")

    assert "branches: [release]" in workflow
    assert "paths: [release-manifest.json]" in workflow
    assert "RELEASE_TAG: ${{ steps.version.outputs.tag }}" in workflow
    assert "release-manifest.json does not match pyproject.toml" in workflow
    assert '--target "$GITHUB_SHA"' in workflow
    assert "branches: [main]" not in workflow


def test_windows_updater_is_release_only_backup_first_and_rollback_capable() -> None:
    updater = (PROJECT_ROOT / "runtime/windows/update-value-dca.ps1").read_text(
        encoding="utf-8-sig"
    )

    assert "releases/latest" in updater
    assert "release-manifest.json" in updater
    assert "refs/heads/main" not in updater
    assert "git pull" not in updater
    assert "& $InvestorCli db backup --output $DatabaseBackup" in updater
    assert updater.index("db backup") < updater.index("Installing v$AvailableVersion")
    assert "Restoring v$CurrentVersion" in updater
    assert "code rollback" in updater
    assert "rollback diagnostics" in updater
    assert "--reinstall-package value-dca-agent" in updater
    assert "Start-Process" in updater
    assert "RedirectStandardOutput" in updater
    assert "RedirectStandardError" in updater
    assert "-SkipMcpTest 2>&1" not in updater
    assert "installer stdout: $InstallerLine" in updater
    assert "installer stderr: $InstallerLine" in updater
    assert "Export-ScheduledTask" in updater
    assert "Register-ScheduledTask" in updater
    assert "finalize-update-task.ps1" in updater
    assert "update-state.json" in updater
    assert "Get-InvestorSupervisorProcesses" in updater
    assert "run-investor-core.ps1" in updater
    assert "Stopping managed Core supervisors for update" in updater
    assert updater.index("$Supervisors | Stop-Process -Force") < updater.index(
        '$Processes | Stop-Process -Force'
    )
    assert '"value-dca-investor", "investor-core-operations"' in updater


def test_windows_installer_stops_orphaned_managed_supervisor_before_sync() -> None:
    installer = (PROJECT_ROOT / "install-windows.ps1").read_text(encoding="utf-8-sig")

    assert "Get-InvestorSupervisorProcesses" in installer
    assert "run-investor-core.ps1" in installer
    assert "Stopping the managed Investor Core supervisor" in installer
    assert installer.index("$SupervisorProcesses | Stop-Process -Force") < installer.index(
        "& uv sync --python 3.11"
    )


def test_windows_update_task_finalizer_waits_installs_gui_host_and_refreshes_hermes() -> None:
    finalizer = (PROJECT_ROOT / "runtime/windows/finalize-update-task.ps1").read_text(
        encoding="utf-8-sig"
    )

    assert 'State -ne "Running"' in finalizer
    assert "Register-ScheduledTask" in finalizer
    assert "wscript.exe" in finalizer
    assert "run-powershell-hidden.vbs" in finalizer
    assert "Refresh-HermesGateway" in finalizer
    assert "gateway status --deep" in finalizer
    assert "gateway restart" in finalizer
    assert "new MCP tools will be available to new sessions" in finalizer
    assert "Read-Host" not in finalizer


def test_windows_bootstrap_uses_latest_stable_release() -> None:
    bootstrap = (PROJECT_ROOT / "bootstrap-windows.ps1").read_text(encoding="utf-8-sig")

    assert "releases/latest" in bootstrap
    assert "release-manifest.json" in bootstrap
    assert "raw.githubusercontent.com" not in bootstrap
    assert "-NonInteractive" in bootstrap
    assert "-SkipMcpTest" in bootstrap


def test_windows_ci_parses_powershell_scripts() -> None:
    workflow = (PROJECT_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert "Parse Windows PowerShell scripts" in workflow
    assert "System.Management.Automation.Language.Parser" in workflow
    assert "runner.os == 'Windows'" in workflow


def test_installer_failure_preserves_current_database_and_sidecars(tmp_path):
    import shutil
    import subprocess

    installer = (PROJECT_ROOT / "install-windows.ps1").read_text(encoding="utf-8-sig")
    handler = installer[installer.rindex("\ncatch {") + len("\ncatch {"):]
    handler = handler[:handler.index("\n}\nfinally")]
    assert "Copy-Item" not in handler and "Remove-Item" not in handler
    assert "compatibility proof" in handler and "separate factual review" in handler
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        import pytest

        pytest.skip("PowerShell unavailable; real handler is exercised on Windows CI")
    current = tmp_path / "data"
    current.mkdir()
    for name in ("investor.db", "investor.db-wal", "investor.db-shm"):
        (current / name).write_bytes(b"newly-accepted-facts")
    backup = tmp_path / "old.db"
    backup.write_bytes(b"old-facts")
    script = tmp_path / "failure.ps1"
    script.write_text(
        "$WarningPreference='Stop'; $caught=$false; "
        "$ProjectRoot=$PSScriptRoot; $DatabaseBackupVerified=$true; "
        "$DatabaseBackup=Join-Path $PSScriptRoot 'old.db'; "
        "try { try { throw 'expected-failure' } catch {" + handler +
        "} } catch { if ($_.Exception.Message -ne 'expected-failure') { exit 1 }; "
        "$caught=$true }; if (-not $caught) { exit 2 }",
        encoding="utf-8-sig",
    )
    run = subprocess.run([shell, "-NoProfile", "-File", str(script)], capture_output=True)
    assert run.returncode == 0, run.stderr
    for name in ("investor.db", "investor.db-wal", "investor.db-shm"):
        assert (current / name).is_file()
        assert (current / name).read_bytes() == b"newly-accepted-facts"
    assert backup.read_bytes() == b"old-facts"

