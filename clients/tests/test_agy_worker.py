"""Contract tests for the local AGY skill and outbound Mac worker."""

import io
import json
from pathlib import Path

import pytest

from clients.agy_cli import launch_agent, worker
from clients.mac_cli.agy import read_turns

runner = worker.agy_task
MODEL = runner.DEFAULT_MODEL
REPORT = {"answer": "验证通过", "evidence": ["第 1 行"], "uncertain": []}


def transcript(
    value=REPORT, steps=("user_input", "agent_response", "finish"), text=None, config="strict"
):
    rows = [
        {"event": "init", "init": {"model": MODEL, "permission_mode": config}},
        *[{"event": "step_update", "step_update": {"step_type": s}} for s in steps],
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": text or runner.compact(value),
                "structured_output": value,
            },
        },
    ]
    return b"".join((runner.compact(r) + "\n").encode() for r in rows)


def test_cli_correction_requires_explicit_extra_input_and_matching_typed_answer():
    combined = '{"draft":1}\n' + runner.compact(REPORT)
    steps = ("user_input", "agent_response", "user_input", "agent_response", "finish")
    assert runner.decode_stream(transcript(text=combined, steps=steps), MODEL) == REPORT
    for t in [
        transcript(text=combined),
        transcript(text="{}"),
        transcript(text=combined + "! ", steps=steps),
        transcript(text='{"duplicate":1,"duplicate":2}'),
        transcript(config="auto"),
        transcript() + transcript(),
        transcript(steps=("command",)),
        transcript(steps=("retry",)),
    ]:
        with pytest.raises(runner.TaskError):
            runner.decode_stream(t, MODEL)


def test_task_goes_only_to_stdin_and_automatic_memory_hooks_are_skipped(monkeypatch, tmp_path):
    class Proc:
        returncode = 0

        def __init__(self, argv, **kw):
            assert not any("PRIVATE_PROMPT" in s for s in argv)
            assert not any("PRIVATE_DATA" in s for s in argv)
            assert kw["env"]["MEMORY_KEEPER_ARCHIVE_WORKER"] == "1"
            assert "HAKIMI_TOKEN_ADMIN" not in kw["env"] and "SSH_AUTH_SOCK" not in kw["env"]
            assert "--sandbox" in argv and "--disable-slash-commands" in argv
            assert "--continue" not in argv and "--dangerously-skip-permissions" not in argv
            opts = json.loads(argv[argv.index("--settings") + 1])
            assert not opts["useG1Credits"] and opts["toolPermission"] == "strict"
            assert "mcp(*)" in opts["permissions"]["deny"]

        def communicate(self, data, timeout):
            body = json.loads(data)["message"]["content"]
            assert "PRIVATE_PROMPT" in body and "PRIVATE_DATA" in body
            assert body.startswith(runner.MARKER)
            return transcript(), None

        def poll(self):
            return self.returncode

    monkeypatch.setenv("HAKIMI_TOKEN_ADMIN", "test-only")
    monkeypatch.setenv("SSH_AUTH_SOCK", "test-only")
    monkeypatch.setattr(runner, "executable", lambda: "agy")
    monkeypatch.setattr(runner.subprocess, "Popen", Proc)
    assert runner.execute("PRIVATE_PROMPT", {"name": "PRIVATE_DATA"}, cwd=tmp_path) == REPORT


def test_worker_serves_one_owner_job_without_arbitrary_cli_options(monkeypatch, tmp_path):
    req = {
        "type": "job",
        "id": "a" * 32,
        "system": "summarize",
        "prompt": '{"events":[]}',
        "schema": {"type": "object", "required": ["facts"]},
        "timeout": 20,
    }
    calls = []

    def cli(task, data, **kw):
        calls.append((task, data, kw["timeout"]))
        return {"facts": []}

    monkeypatch.setattr(runner, "execute", cli)
    incoming = io.BytesIO(
        runner.compact(req).encode() + b"\n" + runner.compact(req).encode() + b"\n"
    )
    outgoing = io.BytesIO()
    worker.serve(incoming, outgoing, tmp_path)
    replies = [json.loads(line) for line in outgoing.getvalue().splitlines()]
    assert replies == [
        worker.HELLO,
        {"type": "result", "id": req["id"], "data": {"facts": []}},
    ]
    assert incoming.readline()
    sink = io.BytesIO()
    worker.serve(io.BytesIO(b'{"type":"ping"}\n'), sink, tmp_path)
    assert [json.loads(line) for line in sink.getvalue().splitlines()] == [
        worker.HELLO,
        {"type": "pong"},
    ]
    for kw in [
        {"extra_args": ["--continue"]},
        {"timeout": 0},
        {"prompt": "text"},
        {"zone": "session"},
    ]:
        assert "error" in worker.invoke({**req, **kw}, tmp_path)
    assert calls == [("summarize", {"events": []}, 20)]


def test_mac_agent_only_activates_on_a_loopback_socket(tmp_path):
    job = launch_agent.definition(tmp_path)
    assert not job["KeepAlive"] and not job["RunAtLoad"]
    assert list(job["Sockets"]) == ["AGY"]
    sock = job["Sockets"]["AGY"]
    assert (sock["SockFamily"], sock["SockNodeName"], sock["SockServiceName"]) == (
        "IPv4",
        "127.0.0.1",
        "12152",
    )
    assert job["ProgramArguments"] == [
        "/usr/bin/python3",
        "-I",
        "-B",
        str(tmp_path.resolve() / "worker.py"),
    ]
    assert "StartInterval" not in job and "StartCalendarInterval" not in job
    assert "SSH_AUTH_SOCK" not in job["EnvironmentVariables"]

    launcher = tmp_path / "HakimiMemoryAGY"
    wrapped = launch_agent.definition(tmp_path, launcher=launcher)
    assert wrapped["ProgramArguments"] == [str(launcher), str(tmp_path.resolve() / "worker.py")]
    assert wrapped["AssociatedBundleIdentifiers"] == [launch_agent.LABEL]
    assert wrapped["Sockets"] == job["Sockets"]


@pytest.mark.parametrize("wrapper", ["{}", "<USER_REQUEST>{}</USER_REQUEST>"])
def test_worker_and_cli_self_corrections_are_never_reconciled_as_human_turns(tmp_path, wrapper):
    from scripts.scan_agy_backups import transcript as backup_turns

    path = Path(tmp_path) / "transcript_full.jsonl"
    rows = [
        ("USER_INPUT", wrapper.format(runner.MARKER + "\n核对<USER_REQUEST>输入</USER_REQUEST>")),
        ("PLANNER_RESPONSE", "draft"),
        ("USER_INPUT", "请修正字段名"),
        ("PLANNER_RESPONSE", "final response"),
    ]
    path.write_text(
        "".join(
            json.dumps(
                dict(
                    content=m,
                    type=k,
                    step_index=i,
                    status="DONE",
                    created_at="2026-01-01T00:00:00Z",
                )
            )
            + "\n"
            for i, (k, m) in enumerate(rows)
        )
    )
    assert not read_turns(path, "test-session", [])
    with path.open("rb") as stream:
        assert not backup_turns(stream, set())
