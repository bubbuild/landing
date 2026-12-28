import json
import os
import re
import sqlite3
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from landing.cli import create_cli_app, main
from tests.conftest import completion


@pytest.mark.parametrize("spill_reads", [True, False])
def test_explain_can_use_evidence_in_a_large_file(tmp_path, model, monkeypatch, capsys, spill_reads):
    (tmp_path / "report.txt").write_text("log entry\n" * 2000 + "reference=approved\n" + "log entry\n" * 2000)
    if not spill_reads:
        monkeypatch.setenv("LANDING_MODES", '{"explainer":{"excluded_tools":["spill.read"]}}')

    async def inspect(**kwargs):
        evidence = str(kwargs["messages"])
        if "reference=approved" in evidence:
            return completion("Deployment reference: approved")
        if handle := re.search(r"handle: ([a-f0-9]+)", evidence):
            return completion(tool="spill_read", arguments={"handle": handle[1], "count": 4})
        return completion("The deployment reference is missing.")

    responses, _ = model
    responses.extend([completion(tool="fs_read", arguments={"path": "report.txt"}), inspect, inspect])
    assert (
        main([
            "--db",
            str(tmp_path / "landing.sqlite3"),
            "explain",
            "Identify the deployment reference in report.txt.",
            "--workspace",
            str(tmp_path),
        ])
        == 0
    )
    assert capsys.readouterr().out.strip() == "Deployment reference: approved"


@pytest.mark.parametrize(
    ("command", "mode"),
    [
        ("triage", "issuer"),
        ("fix", "fixer"),
        ("review", "gatekeeper"),
        ("explain", "explainer"),
        ("bump", "bumper"),
    ],
)
def test_cli_modes_complete_and_reopen_history(tmp_path, model, capsys, command, mode):
    responses, _ = model
    if mode == "gatekeeper":
        responses.append(completion(tool="decide", arguments={"decision": "allow"}))
    responses.append(completion("The requested work is complete."))
    database = str(tmp_path / "landing.sqlite3")
    source = tmp_path / "evidence.txt"
    source.write_text("A reproducible example.")
    assert main(["--db", database, command, "Review the example.", "--input", str(source), "--json"]) == 0
    action = json.loads(capsys.readouterr().out)
    assert action["result"] == "The requested work is complete."
    assert action["mode"] == mode
    assert main(["--db", database, "action", "view", action["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == action


def test_delegated_text_cannot_execute_a_command(tmp_path, model, capsys):
    model[0].append(completion("Explained the literal command."))
    assert (
        main([
            "--db",
            str(tmp_path / "landing.sqlite3"),
            "explain",
            ",touch delegated-command",
            "--workspace",
            str(tmp_path),
        ])
        == 0
    )
    assert "Explained the literal command." in capsys.readouterr().out
    assert not (tmp_path / "delegated-command").exists()


def test_cli_delegations_do_not_share_model_history(tmp_path, model):
    responses, requests = model
    responses.extend([completion("The first answer."), completion("The second answer.")])
    database = str(tmp_path / "landing.sqlite3")
    assert main(["--db", database, "explain", "Explain the first-task evidence."]) == 0
    assert main(["--db", database, "fix", "Fix the second problem."]) == 0
    second = json.dumps(requests[1]["messages"])
    assert "first-task evidence" not in second
    assert "The first answer." not in second


def test_newer_database_is_left_unchanged(tmp_path, capsys):
    path = tmp_path / "landing.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 99")
    assert main(["--db", str(path), "action", "list"]) == 2
    assert "newer Landing release" in capsys.readouterr().err
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (99,)
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []


@pytest.mark.parametrize("decision", ["allow", "block", "inconclusive"])
def test_ci_exit_status(tmp_path, model, capsys, decision):
    responses, _ = model
    responses.extend([
        completion(tool="decide", arguments={"decision": decision}),
        completion("Reviewed the evidence."),
    ])
    assert main(["--db", str(tmp_path / "landing.sqlite3"), "review", "Review the change.", "--json"]) == (
        decision != "allow"
    )
    assert json.loads(capsys.readouterr().out)["decision"] == decision


def test_usage_errors_have_exit_two_and_json(tmp_path, capsys):
    assert main(["--db", str(tmp_path / "landing.sqlite3"), "triage", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_request"
    assert main(["action", "list", "--limit", "0", "--json"]) == 2
    diagnostic = capsys.readouterr()
    assert not diagnostic.out
    assert "limit" in diagnostic.err


def test_cli_reads_piped_evidence_and_writes_json_result(tmp_path, model):
    from tests.test_repository import report_reference

    responses, _ = model
    responses.append(report_reference)
    destination = tmp_path / "result.json"
    result = CliRunner().invoke(
        create_cli_app(),
        ["--db", str(tmp_path / "landing.sqlite3"), "explain", "--input", "-", "--output", str(destination), "--json"],
        input="reference=approved",
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["result"] == "Deployment reference: approved"
    assert json.loads(destination.read_text())["result"] == "Deployment reference: approved"


def run_in_shell(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 -- exercise the installed CLI with explicit arguments.
        ["/bin/bash", "-c", '"$0" "$@" || exit', sys.executable, *arguments],
        capture_output=True,
        text=True,
        env={**os.environ, "GITHUB_ACTIONS": "true", "FORCE_COLOR": "1"},
        check=False,
    )


@pytest.mark.parametrize(
    ("arguments", "status"),
    [
        (["triage", "--help"], 0),
        (["--show-completion"], 0),
        (["action", "list", "--limit", "0", "--json"], 2),
    ],
)
def test_captured_help_and_diagnostics_remain_plain_in_ci(arguments, status):
    # Without /proc, shellingham lists processes with ps, which omits processes lacking a terminal (macOS CI).
    if (
        "--show-completion" in arguments
        and run_in_shell("-c", "import shellingham; shellingham.detect_shell()").returncode
    ):
        pytest.skip("Typer cannot detect the calling shell in this environment.")
    result = run_in_shell("-m", "landing", *arguments)
    assert result.returncode == status
    assert "\x1b[" not in result.stdout + result.stderr
    if status:
        assert not result.stdout
        assert "--limit" in result.stderr
    elif "--show-completion" in arguments:
        assert "_LANDING_COMPLETE" in result.stdout
    else:
        assert "--help" in result.stdout


def test_fix_uses_selected_workspace_for_files_and_shell(tmp_path, model, monkeypatch):
    responses, _ = model
    caller = tmp_path / "caller"
    candidate = tmp_path / "candidate"
    caller.mkdir()
    candidate.mkdir()
    monkeypatch.chdir(caller)
    responses.extend([
        completion(tool="fs_write", arguments={"path": "answer.txt", "content": "42"}),
        completion(tool="bash", arguments={"command": 'test "$(cat answer.txt)" = 42'}),
        completion("Wrote and checked the candidate's answer."),
    ])
    database = tmp_path / "landing.sqlite3"
    app = create_cli_app()
    options = ["--db", str(database)]
    workspace = ["--workspace", str(candidate)]
    runner = CliRunner()
    result = runner.invoke(app, [*options, "fix", "Write the answer.", *workspace, "--json"])
    assert result.exit_code == 0, result.output
    action = json.loads(result.stdout)
    assert action["status"] == "completed"
    result = runner.invoke(app, [*options[:2], "action", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [action]
    assert (candidate / "answer.txt").read_text() == "42"
    assert not (caller / "answer.txt").exists()


@pytest.mark.parametrize("workspace", [None, "../candidate"])
def test_retry_keeps_original_workspace_after_changing_directory(tmp_path, model, monkeypatch, capsys, workspace):
    candidate = tmp_path / "candidate"
    caller = tmp_path / "caller"
    candidate.mkdir()
    caller.mkdir()
    monkeypatch.chdir(candidate if workspace is None else caller)
    responses, _ = model
    responses.extend([
        completion(tool="fs_write", arguments={"path": "answer.txt", "content": "initial"}),
        completion("Saved the answer."),
        completion(tool="fs_write", arguments={"path": "answer.txt", "content": "retried"}),
        completion("Saved the retry."),
    ])
    options = ["--db", str(tmp_path / "landing.sqlite3")]
    selection = ["--workspace", workspace] if workspace is not None else []
    assert main([*options, "fix", "Write the answer.", *selection, "--json"]) == 0
    action = json.loads(capsys.readouterr().out)
    assert (candidate / "answer.txt").read_text() == "initial"
    elsewhere = tmp_path / "other" / "caller"
    elsewhere.mkdir(parents=True)
    alternate = elsewhere.parent / "candidate"
    alternate.mkdir()
    monkeypatch.chdir(elsewhere)
    assert main([*options, "action", "retry", action["id"], "--json"]) == 0
    assert (candidate / "answer.txt").read_text() == "retried"
    assert not (elsewhere / "answer.txt").exists()
    assert not (alternate / "answer.txt").exists()


def test_bump_keeps_edits_and_result_when_required_check_fails(tmp_path, model, capsys):
    responses, _ = model
    explanation = "Prepared version 2; compatibility remains unvalidated."
    responses.extend([
        completion(tool="fs_write", arguments={"path": "version.txt", "content": "2"}),
        completion(explanation),
    ])
    database = str(tmp_path / "landing.sqlite3")
    assert (
        main([
            "--db",
            database,
            "bump",
            "Prepare version 2.",
            "--workspace",
            str(tmp_path),
            "--check",
            "false",
            "--json",
        ])
        == 1
    )
    action = json.loads(capsys.readouterr().out)
    assert action["status"] == "failed"
    assert action["result"] == explanation
    assert (tmp_path / "version.txt").read_text() == "2"


def test_malformed_tool_call_leaves_inspectable_diagnostics_without_arguments(tmp_path, model, monkeypatch, capsys):
    monkeypatch.setenv("LANDING_MAX_STEPS", "1")
    responses, _ = model
    response = completion(tool="bash", arguments={"command": "unused"})
    response.choices[0].message.tool_calls[0].function.arguments = '{"command": "sensitive-task-value"'
    responses.append(response)
    database = str(tmp_path / "landing.sqlite3")
    assert main(["--db", database, "review", "Review the candidate.", "--json"]) == 1
    action = json.loads(capsys.readouterr().out)
    assert action["status"] == "failed"
    assert action["decision"] is None
    assert action["error"]["message"] == "max_steps_reached=1"
    assert main(["--db", database, "action", "logs", action["id"]]) == 0
    diagnostic = capsys.readouterr().out
    assert "model.failure" in diagnostic
    assert "invalid_input" in diagnostic
    assert "not valid JSON" in diagnostic
    assert "bash" in diagnostic
    assert "sensitive-task-value" not in diagnostic


def test_malformed_tool_call_can_recover_on_retry_without_leaking_arguments(tmp_path, model, capsys):
    responses, requests = model
    malformed = completion(tool="bash", arguments={"command": "unused"})
    malformed.choices[0].message.tool_calls[0].function.arguments = '{"command": "sensitive-task-value"'
    responses.extend([
        malformed,
        completion(tool="decide", arguments={"decision": "allow"}),
        completion("Looks good."),
    ])
    database = str(tmp_path / "landing.sqlite3")
    assert main(["--db", database, "review", "Review the candidate.", "--json"]) == 0
    action = json.loads(capsys.readouterr().out)
    assert action["status"] == "completed"
    assert action["decision"] == "allow"
    assert "not valid JSON" in json.dumps(requests[1]["messages"])
    assert main(["--db", database, "action", "logs", action["id"]]) == 0
    diagnostic = capsys.readouterr().out
    assert "sensitive-task-value" not in diagnostic
