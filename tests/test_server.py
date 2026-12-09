from __future__ import annotations

import asyncio
import base64
import os
import signal
from pathlib import Path

import pytest

from mcp_server_commands.processes import DEFAULT_MAX_OUTPUT_BYTES, execute, get_process
from mcp_server_commands.server import create_server


async def test_run_bash_heredoc() -> None:
    result = await execute("bash", "cat <<EOF\nline one\nline two\nEOF")
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "line one\nline two\n"


async def test_run_bash_pipe_and_brace() -> None:
    result = await execute("bash", "echo {a,b,c} | tr ' ' '\\n'")
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "a\nb\nc\n"


async def test_run_bash_variable_expansion_and_command_substitution() -> None:
    result = await execute(
        "bash", 'name=world; echo "hello $name"; echo "$(printf sub)"'
    )
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "hello world\nsub\n"


async def test_run_bash_here_string() -> None:
    result = await execute("bash", 'cat <<< "hello"')
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "hello\n"


async def test_run_bash_conditional() -> None:
    result = await execute("bash", "[[ 5 -gt 3 ]] && echo yes")
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "yes\n"


async def test_run_bash_chaining() -> None:
    result = await execute("bash", "false || echo fallback")
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "fallback\n"


async def test_run_bash_multiline_script() -> None:
    result = await execute("bash", 'for i in 1 2 3; do echo "n=$i"; done')
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "n=1\nn=2\nn=3\n"


async def test_run_xonsh_python_expression() -> None:
    result = await execute("xonsh", "print(sum([1, 2, 3, 4]))")
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "10\n"


async def test_run_xonsh_python_shell_interop() -> None:
    result = await execute("xonsh", "print(int($(echo 5)) * 2)")
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "10\n"


async def test_run_bash_nonzero_exit_is_error() -> None:
    result = await execute("bash", "exit 3")
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 3
    assert result.isError is True


async def test_run_bash_timeout_terminates_process_group() -> None:
    result = await execute("bash", "sleep 10", timeout_seconds=0.05)
    s = result.structuredContent
    assert s is not None
    assert s["timed_out"] is True
    assert s["exit_code"] != 0


async def test_read_does_not_hang_without_stdin() -> None:
    # `read` with no stdin (devnull) returns a non-zero code quickly instead of
    # hanging waiting for input.
    result = await execute("bash", "read foo", timeout_seconds=5)
    s = result.structuredContent
    assert s is not None
    assert result.isError is True
    assert s.get("timed_out") is not True
    assert s["exit_code"] != 0


async def test_cancellation_kills_running_process(tmp_path: Path) -> None:
    # Mirrors the e2e test_tool_call_cancel: cancelling the request must stop
    # the running process (it should never reach the marker write).
    marker = tmp_path / "marker"
    task = asyncio.create_task(
        execute("bash", f"sleep 30; echo done > {marker}")
    )
    await asyncio.sleep(0.5)  # let the sleep start
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.5)  # give SIGTERM a moment
    assert not marker.exists()


async def test_blocks_recursive_ls() -> None:
    result = await execute("bash", "ls -R")
    s = result.structuredContent
    assert s is not None
    assert result.isError is True
    assert "Command blocked: recursive ls" in s["error"]


async def test_blocks_recursive_ls_with_extra_whitespace() -> None:
    result = await execute("bash", "ls    -R")
    s = result.structuredContent
    assert s is not None
    assert result.isError is True
    assert "Command blocked: recursive ls" in s["error"]


async def test_blocks_recursive_ls_via_bash_lc() -> None:
    result = await execute("bash", "bash -lc ls -R")
    s = result.structuredContent
    assert s is not None
    assert result.isError is True
    assert "Command blocked: recursive ls" in s["error"]


async def test_allows_non_recursive_ls_in_arguments() -> None:
    result = await execute("bash", "echo foo the ls -R bar")
    s = result.structuredContent
    assert s is not None
    assert result.isError is False
    assert s["exit_code"] == 0


async def test_background_run_bash_returns_token() -> None:
    result = await execute("bash", "sleep 0.2", background=True)
    s = result.structuredContent
    assert s is not None
    assert s["background"] is True
    assert s["token"]
    assert get_process(s["token"]) is not None


async def test_process_status_reports_done_and_result() -> None:
    result = await execute("bash", "echo hello", background=True)
    s = result.structuredContent
    assert s is not None
    token = s["token"]

    for _ in range(20):
        bg = get_process(token)
        if bg and bg.done:
            break
        await asyncio.sleep(0.05)

    status = await create_server().call_tool("process_status", {"token": token})
    ss = status.structuredContent or {}
    assert ss["done"] is True
    assert "hello" in ss["result"]["stdout"]


async def test_process_status_drains_stdout_buffer() -> None:
    server = create_server()
    result = await execute(
        "bash", "echo first && sleep 1 && echo second", background=True
    )
    s = result.structuredContent
    assert s is not None
    token = s["token"]
    bg = get_process(token)
    assert bg is not None

    # Wait until "first" lands in the buffer but the process is still running.
    for _ in range(20):
        if "first" in bg.stdout_buffer and not bg.done:
            break
        await asyncio.sleep(0.05)
    assert bg.done is False
    assert "first" in bg.stdout_buffer
    assert "second" not in bg.stdout_buffer

    # First poll: sees "first", then drains.
    status = await server.call_tool("process_status", {"token": token})
    ss = status.structuredContent or {}
    assert ss["done"] is False
    assert "first" in ss.get("stdout", "")
    assert "second" not in ss.get("stdout", "")
    assert bg.stdout_buffer == ""

    # Second poll (before "second" arrives): no output, since drained.
    status2 = await server.call_tool("process_status", {"token": token})
    ss2 = status2.structuredContent or {}
    assert ss2["done"] is False
    assert "stdout" not in ss2 or ss2["stdout"] == ""

    # Clean up.
    await server.call_tool("process_stop", {"token": token})


async def test_process_stop_kills_background() -> None:
    result = await execute("bash", "sleep 30", background=True)
    s = result.structuredContent
    assert s is not None
    token = s["token"]

    stop = await create_server().call_tool("process_stop", {"token": token})
    ss = stop.structuredContent or {}
    assert ss["stopped"] is True

    # The process should finish shortly after being stopped.
    for _ in range(30):
        bg = get_process(token)
        if bg and bg.done:
            break
        await asyncio.sleep(0.05)
    assert bg is not None and bg.done is True


async def test_process_stop_is_idempotent() -> None:
    result = await execute("bash", "sleep 30", background=True)
    s = result.structuredContent
    assert s is not None
    token = s["token"]

    # First stop actually kills it.
    stop = await create_server().call_tool("process_stop", {"token": token})
    assert stop.structuredContent or {}
    assert stop.isError is False

    # Wait for the process to finish, then stop again: not an error.
    for _ in range(30):
        bg = get_process(token)
        if bg and bg.done:
            break
        await asyncio.sleep(0.05)

    stop_again = await create_server().call_tool("process_stop", {"token": token})
    ss = stop_again.structuredContent or {}
    assert stop_again.isError is False
    assert ss["stopped"] is False


async def test_process_stop_escalates_to_sigkill() -> None:
    # A process that ignores SIGTERM must still be stopped via SIGKILL escalation.
    result = await execute(
        "bash",
        'trap "" TERM; python3 -c "import signal,time; '
        'signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"',
        background=True,
    )
    s = result.structuredContent
    assert s is not None
    token = s["token"]

    stop = await create_server().call_tool("process_stop", {"token": token})
    assert stop.isError is False

    for _ in range(60):  # allow the 2s escalation + settle
        bg = get_process(token)
        if bg and bg.done:
            break
        await asyncio.sleep(0.1)
    assert bg is not None and bg.done is True


async def test_external_kill_reports_sigkill() -> None:
    # Mirrors the TS "external kill -9 -> SIGNAL: SIGKILL" case.
    result = await execute("bash", "sleep 30", background=True)
    s = result.structuredContent
    assert s is not None
    os.killpg(s["pid"], signal.SIGKILL)

    for _ in range(30):
        bg = get_process(s["token"])
        if bg and bg.done:
            break
        await asyncio.sleep(0.05)

    status = await create_server().call_tool("process_status", {"token": s["token"]})
    ss = status.structuredContent or {}
    assert ss["done"] is True
    assert ss["result"]["signal"] == "SIGKILL"


def test_server_exposes_tools() -> None:
    server = create_server()
    tools = server._tool_manager.list_tools()
    names = [tool.name for tool in tools]
    assert names == ["run_bash", "run_xonsh", "process_status", "process_stop"]


async def test_run_bash_via_tool() -> None:
    server = create_server()
    result = await server.call_tool("run_bash", {"command_line": "echo tool"})
    s = result.structuredContent or {}
    assert s["exit_code"] == 0
    assert s["stdout"] == "tool\n"


@pytest.mark.parametrize("alias", ["command", "cmd", "cmdline", "script"])
async def test_run_bash_accepts_command_aliases(alias: str) -> None:
    # Models sometimes hallucinate plausible argument names; fold them in.
    server = create_server()
    result = await server.call_tool("run_bash", {alias: "echo aliased"})
    s = result.structuredContent or {}
    assert s["exit_code"] == 0
    assert s["stdout"] == "aliased\n"


@pytest.mark.parametrize("alias", ["command", "cmd", "source", "script"])
async def test_run_xonsh_accepts_code_aliases(alias: str) -> None:
    server = create_server()
    result = await server.call_tool("run_xonsh", {alias: "print('aliased')"})
    s = result.structuredContent or {}
    assert s["exit_code"] == 0
    assert "aliased" in s["stdout"]


async def test_run_bash_schema_does_not_expose_command_alias() -> None:
    # The alias is tolerated at call time but never published in the schema.
    server = create_server()
    tools = await server.list_tools()
    run_bash_tool = next(t for t in tools if t.name == "run_bash")
    properties = run_bash_tool.inputSchema["properties"]
    assert "command" not in properties
    assert "command_line" in properties


async def test_run_bash_without_command_is_error() -> None:
    server = create_server()
    with pytest.raises(Exception) as exc_info:
        await server.call_tool("run_bash", {})
    assert "missing required argument 'command_line'" in str(exc_info.value)


async def test_missing_required_argument_error_is_readable() -> None:
    # Plain validation (not pydantic) gives a concise, actionable message.
    server = create_server()
    with pytest.raises(Exception) as exc_info:
        await server.call_tool("process_status", {})
    assert "missing required argument 'token'" in str(exc_info.value)


async def test_wrong_type_error_is_readable() -> None:
    server = create_server()
    with pytest.raises(Exception) as exc_info:
        await server.call_tool("run_bash", {"command_line": "echo hi", "timeout_seconds": "abc"})
    assert "'timeout_seconds' must be a number" in str(exc_info.value)


@pytest.mark.parametrize("kind", ["bash", "xonsh"])
@pytest.mark.parametrize("background", [False, True])
async def test_large_output_is_saved_in_full(kind: str, background: bool) -> None:
    payload = base64.b64encode(b"image bytes" * 100000).decode()
    stdout = "data:image/png;base64," + payload + "\n"
    stderr = "diagnostic" * 20000
    # Exercise the public tools, including background collection, beyond the cap.
    code = "import sys, base64; print('data:image/png;base64,' + base64.b64encode(b'image bytes' * 100000).decode()); _ = sys.stderr.write('diagnostic' * 20000)"
    server = create_server()
    args = {"code": code} if kind == "xonsh" else {
        "command_line": "python3 - <<'PY'\n" + code + "\nPY"
    }
    result = await server.call_tool("run_" + kind, {**args, "background": background})
    s = result.structuredContent or {}
    if background:
        bg = get_process(s["token"])
        assert bg is not None and bg.task is not None
        finished = await bg.task
        s = finished.structuredContent or {}
    assert s["exit_code"] == 0
    assert s["stdout"] == s["stderr"] == ""
    for name, expected in (("stdout", stdout), ("stderr", stderr)):
        path = Path(s[name + "_file"])
        try:
            assert path.read_bytes() == expected.encode()
            assert path.stat().st_mode & 0o777 == 0o600
        finally:
            path.unlink()
    assert s["stdout_truncated"] is True
    assert s["stderr_truncated"] is True
    assert s["stdout_bytes"] == len(stdout.encode())
    assert s["stderr_bytes"] == len(stderr.encode())


async def test_run_xonsh_via_tool() -> None:
    server = create_server()
    result = await server.call_tool("run_xonsh", {"code": "print('tool')"})
    s = result.structuredContent or {}
    assert s["exit_code"] == 0
    assert s["stdout"] == "tool\n"


async def test_run_bash_stdin() -> None:
    result = await execute("bash", "cat", stdin="hello from stdin")
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "hello from stdin"


async def test_run_bash_cwd(tmp_path: Path) -> None:
    result = await execute("bash", "pwd", cwd=str(tmp_path))
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == str(tmp_path) + "\n"


async def test_run_bash_default_cwd(tmp_path: Path) -> None:
    result = await execute("bash", "pwd", default_cwd=str(tmp_path))
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == str(tmp_path) + "\n"


async def test_server_workdir_default_via_tool(tmp_path: Path) -> None:
    # Mirrors the old manual tool_call_workdir_pwd test: a server-level workdir
    # is the default when a tool call doesn't pass its own cwd.
    server = create_server(workdir=str(tmp_path))
    result = await server.call_tool("run_bash", {"command_line": "pwd"})
    s = result.structuredContent or {}
    assert s["exit_code"] == 0
    assert s["stdout"] == str(tmp_path) + "\n"


async def test_run_bash_prefers_per_call_cwd(tmp_path: Path) -> None:
    result = await execute(
        "bash", "pwd", cwd=str(tmp_path), default_cwd="/"
    )
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == str(tmp_path) + "\n"


async def test_run_bash_command_not_found() -> None:
    result = await execute("bash", "shell_nonexistentcommand")
    s = result.structuredContent
    assert s is not None
    assert result.isError is True
    assert s["exit_code"] == 127


async def test_validates_empty_command_line() -> None:
    with pytest.raises(ValueError, match="code must not be empty"):
        await execute("bash", "   ")


async def test_run_xonsh_stdin_and_env() -> None:
    result = await execute(
        "xonsh",
        "import os, sys\nprint(os.environ['MCP_TEST'])\nprint(sys.stdin.read())",
        stdin="from stdin",
        env={"MCP_TEST": "from env"},
    )
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"].splitlines() == ["from env", "from stdin"]


async def test_ripgrep_does_not_hang_on_missing_stdin() -> None:
    # Edge case: with no stdin, ripgrep must not detect a readable stdin socket
    # and hang (this bit the Node implementation). /dev/null stdin avoids it.
    result = await execute("bash", "rg --no-config --debug foo", timeout_seconds=3)
    s = result.structuredContent
    assert s is not None
    assert "is_stdin_readable=true" not in s.get("stderr", "")


async def test_ripgrep_can_search_stdin_when_provided() -> None:
    result = await execute(
        "bash", "rg --no-config bar", stdin="foo\nbar\nbaz", timeout_seconds=5
    )
    s = result.structuredContent
    assert s is not None
    assert s["exit_code"] == 0
    assert s["stdout"] == "bar\n"


async def test_running_background_polls_cannot_bypass_output_cap() -> None:
    server = create_server()
    size = DEFAULT_MAX_OUTPUT_BYTES + 4096
    code = (
        f"import sys,time; sys.stdout.write('x'*{size}); sys.stdout.flush(); "
        f"sys.stderr.write('e'*{size}); sys.stderr.flush(); time.sleep(10)"
    )
    initial = await server.call_tool("run_bash", {
        "command_line": "python3 - <<'PY'\n" + code + "\nPY",
        "background": True,
    })
    token = initial.structuredContent["token"]
    bg = get_process(token)
    try:
        for _ in range(200):
            if bg.stdout_bytes == size and bg.stderr_bytes == size:
                break
            await asyncio.sleep(0.01)
        polled = (await server.call_tool("process_status", {"token": token})).structuredContent
        assert polled["done"] is False
        for name, char in (("stdout", "x"), ("stderr", "e")):
            assert polled[name] == ""
            assert Path(polled[name + "_file"]).read_bytes() == char.encode() * size
            assert polled[name + "_truncated"] is True
            assert polled[name + "_bytes"] == size
        again = (await server.call_tool("process_status", {"token": token})).structuredContent
        assert again["stdout"] == again["stderr"] == ""
        assert again["stdout_file"] == polled["stdout_file"]
    finally:
        await server.call_tool("process_stop", {"token": token})
        await bg.task
        for capture in bg.captures.values():
            if capture.path:
                Path(capture.path).unlink(missing_ok=True)


@pytest.mark.parametrize("size", [DEFAULT_MAX_OUTPUT_BYTES, DEFAULT_MAX_OUTPUT_BYTES + 1])
async def test_spill_boundary_preserves_small_stream_and_original_bytes(size: int) -> None:
    result = await execute("bash", f"python3 - <<'PY'\nimport sys\nsys.stdout.buffer.write(b'x'*{size})\nsys.stderr.write('small diagnostic')\nPY")
    s = result.structuredContent
    assert s["stderr"] == "small diagnostic"
    assert "stderr_file" not in s
    if size <= DEFAULT_MAX_OUTPUT_BYTES:
        assert s["stdout"] == "x" * size
        assert "stdout_file" not in s
    else:
        assert s["stdout"] == ""
        path = Path(s["stdout_file"])
        try:
            assert path.read_bytes() == b"x" * size
            # The agent can narrow output with grep and stay below the same limit.
            narrowed = await execute("bash", "head -c 10 " + str(path))
            assert narrowed.structuredContent["stdout"] == "x" * 10
            assert "stdout_file" not in narrowed.structuredContent
        finally:
            path.unlink()


@pytest.mark.parametrize(("command", "status", "stream", "has_hint"), [
    ("ssh host 'ls \"$d\"'", 1, "stderr", True),
    ("ssh host bash -s", 1, "stderr", False),
    ("ssh host 'bash -lc false'", 1, "stderr", False),
    ("ssh host ls", 0, "stderr", False),
    ("ssh host ls", 1, "stdout", False),
    ("echo ssh host", 1, "stderr", False),
])
async def test_ssh_xonsh_failure_hint(tmp_path, command, status, stream, has_hint):
    marker = "xonsh: For full traceback set: $XONSH_SHOW_TRACEBACK = True"
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/sh\necho '{marker}' >&{2 if stream == 'stderr' else 1}\nexit {status}\n")
    ssh.chmod(0o755)
    if command.startswith("echo"):
        command += f"; echo '{marker}' >&2; exit {status}"
    result = await execute("bash", command, env={"PATH": f"{tmp_path}:{os.environ['PATH']}"})
    fields = result.structuredContent
    assert fields["exit_code"] == status
    assert marker in fields[stream]
    assert ("hint" in fields) == has_hint
