"""Gateway unit tests: fast, no proxied subprocesses.

Moved here from the former aircraft-mcp repository when the gateway was
merged into agent-mcp (2026-10-05).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

from fastmcp import Client

from aircraft_mcp.progress import ProgressLog, stage_for
from aircraft_mcp.runlog import read_blob
from aircraft_mcp.server import SERVERS, build_gateway


def test_stage_mapping():
    assert stage_for("tigl_open_cpacs") == "Geometry"
    assert stage_for("su2_generate_mesh_from_step") == "Meshing"
    assert stage_for("su2_run_su2_solver") == "Flow solve"
    assert stage_for("pycycle_run_cycle") == "Engine cycle"
    assert stage_for("nseg_run_mission") == "Mission"
    assert stage_for("aviary_run_mission") == "Mission"
    assert stage_for("run_aircraft_analysis") == "Local agent run"
    # the planner's in-process tools
    assert stage_for("tigl_export_geometry") == "Geometry"
    assert stage_for("su2_run_aero") == "Flow solve"
    assert stage_for("report_done") == "Report"


def test_progress_log_roundtrip(tmp_path):
    log = ProgressLog(tmp_path)
    log.start("c1", "su2_run_su2_solver")
    log.end("c1", "su2_run_su2_solver", ok=True)
    events = log.tail(10)
    assert [e["event"] for e in events] == ["start", "end"]
    assert events[1]["duration_s"] is not None
    snap = json.loads(log.current_path.read_text())
    assert snap["last_event"]["ok"] is True


def test_gateway_native_tools_without_proxies(tmp_path):
    skip = {p for p, _ in SERVERS}
    gw, log, skipped = build_gateway(state_dir=tmp_path, skip=skip)
    assert len(skipped) == 5

    async def check():
        async with Client(gw) as c:
            tools = {t.name for t in await c.list_tools()}
            assert {"gateway_status", "get_progress", "run_aircraft_analysis"} <= tools
            r = await c.call_tool("gateway_status", {})
            assert r.data["mounted"] == []
            # middleware wrote events for this very call
            r2 = await c.call_tool("get_progress", {"last_n": 10})
            assert any(e["tool"] == "gateway_status" for e in r2.data["events"])

    asyncio.run(check())


def test_mode_b_guardrails(tmp_path, monkeypatch):
    from aircraft_mcp import local_agent

    out = local_agent.run_local_agent("x", "secret/f25_case/aircraft.xml")
    assert out["error"]["type"] == "restricted_data_refused"
    out = local_agent.run_local_agent("x", "data/dlr_restricted/aircraft.xml")
    assert out["error"]["type"] == "restricted_data_refused"

    monkeypatch.setenv("AIRCRAFT_MCP_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(local_agent, "project_root", lambda: None)
    out = local_agent.run_local_agent("x", "canards.xml")
    assert out["error"]["type"] == "missing_dependency"


def test_mode_b_missing_cpacs(monkeypatch, tmp_path):
    from aircraft_mcp import local_agent

    (tmp_path / "agent-mcp").mkdir()
    (tmp_path / "agent-mcp" / "hybrid_agent.py").write_text("# real file")
    monkeypatch.setattr(local_agent, "project_root", lambda: tmp_path)
    out = local_agent.run_local_agent("x", "nope.xml")
    assert out["error"]["type"] == "missing_input"


def test_dashboard_serves_status(tmp_path, monkeypatch):
    import socket
    import threading

    from aircraft_mcp.dashboard import serve_dashboard

    monkeypatch.delenv("AIRCRAFT_DASHBOARD_HOST", raising=False)
    log = ProgressLog(tmp_path)
    log.start("c1", "tigl_open_cpacs")
    log.end("c1", "tigl_open_cpacs", ok=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    t = threading.Thread(target=serve_dashboard, args=(log, port), daemon=True)
    t.start()
    import time

    deadline = time.time() + 5
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/status.json", timeout=2) as r:
                last = json.loads(r.read())
            break
        except Exception as exc:
            last = exc
            time.sleep(0.2)
    assert isinstance(last, dict), last
    assert last["events"][-1]["tool"] == "tigl_open_cpacs"
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as r:
        assert b"Aircraft analysis" in r.read()


def test_project_root_finds_hybrid_agent_beside_the_package(monkeypatch):
    from aircraft_mcp import local_agent

    monkeypatch.delenv("AIRCRAFT_MCP_PROJECT_ROOT", raising=False)
    root = local_agent.project_root()
    here = Path(__file__).resolve().parent
    assert root == here.parent
    assert local_agent._hybrid_script(root) == here / "hybrid_agent.py"


def test_gateway_logs_full_arguments_and_results(tmp_path):
    """Every call through the gateway is in its session log, in full; a long
    string is stored unaltered in blobs/."""
    skip = {p for p, _ in SERVERS}
    gw, log, _ = build_gateway(state_dir=tmp_path, skip=skip)
    big = "Q" * 30_000

    @gw.tool
    def echo_tool(text: str, n: int = 1) -> dict:
        """Test-only tool that returns its input."""
        return {"echo": text, "n": n}

    async def go():
        async with Client(gw) as c:
            await c.call_tool("echo_tool", {"text": big, "n": 3})
            await c.call_tool("gateway_status", {})

    asyncio.run(go())
    rl = gw.stage_middleware.runlog
    events = [json.loads(x) for x in (rl.path / "events.jsonl").read_text().splitlines()]
    kinds = [e["kind"] for e in events]
    assert kinds[:5] == ["session_start", "tool_call", "tool_result", "tool_call", "tool_result"]
    call, result = events[1], events[2]
    assert call["name"] == "echo_tool" and call["args"]["n"] == 3
    assert read_blob(rl.path, call["args"]["text"]) == big
    assert result["ok"] is True and result["duration_s"] is not None
    assert read_blob(rl.path, result["result"]["echo"]) == big
    status = events[4]["result"]
    assert status["session_log"] == str(rl.path)


def test_gateway_marks_structured_errors(tmp_path):
    skip = {p for p, _ in SERVERS}
    gw, log, _ = build_gateway(state_dir=tmp_path, skip=skip)

    @gw.tool
    def failing_tool() -> dict:
        """Test-only tool returning a structured error."""
        return {"error": {"type": "missing_input", "message": "no mesh"}}

    async def go():
        async with Client(gw) as c:
            await c.call_tool("failing_tool", {})

    asyncio.run(go())
    rl = gw.stage_middleware.runlog
    events = [json.loads(x) for x in (rl.path / "events.jsonl").read_text().splitlines()]
    assert events[-1]["kind"] == "tool_result" and events[-1]["ok"] is False
    assert log.tail(1)[0]["ok"] is False


def test_mode_b_links_the_agent_session(monkeypatch, tmp_path):
    """run_local_agent passes its gateway session id to the agent and returns
    the agent's own session folder. The subprocess is replaced here: this
    exercises the linking logic, not an analysis."""
    from aircraft_mcp import local_agent

    (tmp_path / "agent-mcp").mkdir()
    (tmp_path / "agent-mcp" / "hybrid_agent.py").write_text("# placeholder for the test")
    (tmp_path / "canards.xml").write_text("<cpacs/>")
    child = tmp_path / "runs" / "20261005-000000-abcdef"
    child.mkdir(parents=True)
    (child / "report.html").write_text("<html></html>")
    seen = {}

    def fake_run(cmd, **kw):
        seen["env"] = kw["env"]
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="=== FINAL (planner) ===\nreport text",
            stderr=f"[aircraft-runs] session log: {child}\n",
        )

    monkeypatch.setattr(local_agent, "project_root", lambda: tmp_path)
    monkeypatch.setattr(local_agent.subprocess, "run", fake_run)
    out = local_agent.run_local_agent("x", "canards.xml", parent_session="gw-session-1")
    assert seen["env"]["AIRCRAFT_PARENT_SESSION"] == "gw-session-1"
    assert out["agent_session_dir"] == str(child)
    assert out["agent_report_html"] == str(child / "report.html")
    assert out["final_report"] == "report text"


def test_dashboard_serves_session_reports(tmp_path, monkeypatch):
    import socket

    # The laptop default. The container image sets this to "*", and this
    # suite is also run inside the image.
    monkeypatch.delenv("AIRCRAFT_DASHBOARD_HOST", raising=False)
    monkeypatch.delenv("AIRCRAFT_DASHBOARD_ALLOWED_HOSTS", raising=False)
    import threading
    import time

    from aircraft_mcp.dashboard import serve_dashboard
    from aircraft_mcp.runlog import RunLog

    rl = RunLog.start("test", prompt="hello", announce=False)
    rl.user_prompt("hello dashboard")
    rl.session_end("done", render=False)
    log = ProgressLog(tmp_path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    threading.Thread(target=serve_dashboard, args=(log, port), daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 5
    while True:
        try:
            with urllib.request.urlopen(f"{base}/sessions/", timeout=2) as r:
                index = r.read().decode()
            break
        except Exception:
            if time.time() > deadline:
                raise
            time.sleep(0.2)
    assert f"{rl.path.name}/report.html" in index
    with urllib.request.urlopen(f"{base}/sessions/{rl.path.name}/report.html", timeout=5) as r:
        assert "hello dashboard" in r.read().decode()
    # ".." and "." pass the name pattern, so these reach the folder check
    for bad in (
        "/sessions/../report.html",
        "/sessions/./events.jsonl",
        "/sessions/../meta.json",
        "/sessions/nope/report.html",
    ):
        try:
            urllib.request.urlopen(base + bad, timeout=2)
            raise AssertionError(bad)
        except urllib.error.HTTPError as exc:
            assert exc.code == 404, bad
    assert os.environ["AIRCRAFT_RUNS_DIR"] in str(rl.path)
    # a page on another site, rebound to 127.0.0.1, sends its own Host name
    req = urllib.request.Request(
        f"{base}/sessions/{rl.path.name}/events.jsonl",
        headers={"Host": f"attacker.example:{port}"},
    )
    try:
        urllib.request.urlopen(req, timeout=2)
        raise AssertionError("foreign Host header was served")
    except urllib.error.HTTPError as exc:
        assert exc.code == 403
    with urllib.request.urlopen(
        urllib.request.Request(f"{base}/sessions/", headers={"Host": f"localhost:{port}"}), timeout=2
    ) as r:
        assert r.status == 200


def test_mode_b_restricted_call_leaves_no_trace_in_the_log(tmp_path):
    """The refused path is not written to the gateway's session log (the
    path only matches the patterns; no such file exists)."""
    skip = {p for p, _ in SERVERS}
    gw, _, _ = build_gateway(state_dir=tmp_path, skip=skip)

    async def go():
        async with Client(gw) as c:
            await c.call_tool("gateway_status", {})
            r = await c.call_tool(
                "run_aircraft_analysis",
                {"prompt": "x", "cpacs_path": "data/dlr_restricted/aircraft.xml"},
                raise_on_error=False,
            )
            assert r.data["error"]["type"] == "restricted_data_refused"

    asyncio.run(go())
    rl = gw.stage_middleware.runlog
    text = (rl.path / "events.jsonl").read_text()
    kinds = [json.loads(x)["kind"] for x in text.splitlines()]
    assert kinds == ["session_start", "tool_call", "tool_result", "restricted_not_recorded"]
    assert "dlr" not in text.replace(rl.session, "").lower()


def test_mode_b_lists_only_files_this_run_wrote(monkeypatch, tmp_path):
    """Older runs' files share the artifact names; only newer ones are
    returned. The subprocess is replaced here: this exercises the listing."""
    from aircraft_mcp import local_agent

    (tmp_path / "agent-mcp").mkdir()
    (tmp_path / "agent-mcp" / "hybrid_agent.py").write_text("# placeholder for the test")
    (tmp_path / "canards.xml").write_text("<cpacs/>")
    old = tmp_path / "pipeline_output" / "su2_run_60" / "history.csv"
    old.parent.mkdir(parents=True)
    old.write_text("old")
    os.utime(old, (1_000_000_000, 1_000_000_000))
    new = tmp_path / "pipeline_output" / "su2_run" / "history.csv"

    def fake_run(cmd, **kw):
        new.parent.mkdir(parents=True, exist_ok=True)
        new.write_text("new")
        return subprocess.CompletedProcess(cmd, 0, stdout="=== FINAL (planner) ===\nok", stderr="")

    monkeypatch.setattr(local_agent, "project_root", lambda: tmp_path)
    monkeypatch.setattr(local_agent.subprocess, "run", fake_run)
    out = local_agent.run_local_agent("x", "canards.xml")
    assert out["artifacts"] == [str(new)]


def test_dashboard_never_offers_a_restricted_render(monkeypatch, tmp_path):
    from aircraft_mcp import dashboard, run_files

    monkeypatch.setenv("AIRCRAFT_OUTPUT_ROOT", str(tmp_path / "pipeline_output"))
    monkeypatch.setenv("AIRCRAFT_SESSION_ID", "20261013-000000-cccccc")
    run_files.reset_for_tests()
    folder = run_files.run_folder()
    pub = folder / "cfd_01" / "cp.png"
    hidden = folder / "f25_case" / "cp.png"
    for p, t in ((pub, 1_000_000_000), (hidden, 2_000_000_000)):
        p.parent.mkdir(parents=True)
        p.write_bytes(b"png")
        os.utime(p, (t, t))
    assert dashboard._latest_render() == pub


def test_mode_a_client_lets_the_gateway_record_its_end(monkeypatch):
    """mcp_agent's transport stops the real gateway process when the client
    is done, so the gateway writes session_end (fastmcp's default left it
    running until the client process died). The five servers are skipped."""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fastmcp.client.transports import StdioTransport

    import mcp_agent

    monkeypatch.setattr(mcp_agent, "_server_cmd", lambda: sys.executable)
    transport = mcp_agent._gateway_transport(
        StdioTransport,
        dict(os.environ),
        ["-m", "aircraft_mcp", "--skip", ",".join(p for p, _ in SERVERS)],
    )
    assert transport.keep_alive is False
    runs = Path(os.environ["AIRCRAFT_RUNS_DIR"])

    async def go():
        async with Client(transport) as c:
            await c.call_tool("gateway_status", {})

    asyncio.run(go())
    import time

    deadline = time.time() + 15
    kinds: list[str] = []
    while time.time() < deadline:
        logs = list(runs.glob("*/events.jsonl"))
        if logs:
            kinds = [json.loads(x)["kind"] for x in logs[0].read_text().splitlines()]
            if kinds and kinds[-1] == "session_end":
                break
        time.sleep(0.2)
    assert kinds == ["session_start", "tool_call", "tool_result", "session_end"]


def test_gateway_puts_su2_on_path(monkeypatch, tmp_path):
    """Clients like Kiro start the gateway without the shell profile."""
    import os

    from aircraft_mcp import server

    su2 = tmp_path / "su2bin"
    su2.mkdir()
    monkeypatch.setenv("AIRCRAFT_SU2_BIN", str(su2))
    monkeypatch.setenv("PATH", "/usr/bin")
    assert server._ensure_solver_path() == str(su2)
    assert os.environ["PATH"].split(os.pathsep)[0] == str(su2)
    # idempotent
    server._ensure_solver_path()
    assert os.environ["PATH"].split(os.pathsep).count(str(su2)) == 1


# ---- 2026-10-08: one-call tools, one file per session, session id ----------

PUBLIC = Path(__file__).resolve().parent.parent  # the project root holds the public example files


def test_gateway_offers_the_one_call_tools_without_name_clashes(tmp_path):
    skip = {p for p, _ in SERVERS}
    gw, _, _ = build_gateway(state_dir=tmp_path, skip=skip)

    async def check():
        async with Client(gw) as c:
            tools = {t.name: t for t in await c.list_tools()}
            for name in ("tigl_export_geometry", "su2_run_aero", "pycycle_run_engine",
                         "nseg_run_cpacs_mission", "export_flow_field", "render_flow_image",
                         "compare_cpacs_files"):
                assert name in tools, name
            props = tools["su2_run_aero"].input_schema["properties"]
            assert {"cpacs_path", "mach", "aoa", "altitude_ft", "step_path", "preset"} <= set(props)
            status = (await c.call_tool("gateway_status", {})).data
            assert "su2_run_aero" in status["one_call_tools"]
            assert status["working_file"] is None

    asyncio.run(check())


def test_one_call_tool_runs_the_local_handler_and_the_second_file_is_refused(tmp_path, monkeypatch):
    """The gateway's su2_run_aero is the local agent's registered handler, so it
    sits behind the same one-file rule; the hand-off is refused for a second
    file as well. The solver is replaced by a stand-in that records its calls."""
    import gemma_agent as g

    ran: list[str] = []

    def stand_in(cpacs_path: str, mach: float | None = None) -> dict:
        ran.append(cpacs_path)
        return {"CL": 0.1, "CD": 0.01}

    # Register the stand-in through the agent's own decorator, so it gets
    # exactly the wrapper the real handler has.
    schema = g.TOOLS["su2_run_aero"]["schema"]
    real = g.TOOLS["su2_run_aero"]
    g.tool("su2_run_aero", schema)(stand_in)
    try:
        skip = {p for p, _ in SERVERS}
        gw, _, _ = build_gateway(state_dir=tmp_path, skip=skip)
        a, b = str(tmp_path / "a.xml"), str(tmp_path / "b.xml")

        async def check():
            async with Client(gw) as c:
                r1 = await c.call_tool("su2_run_aero", {"cpacs_path": a}, raise_on_error=False)
                assert r1.data == {"CL": 0.1, "CD": 0.01}
                r2 = await c.call_tool("su2_run_aero", {"cpacs_path": b}, raise_on_error=False)
                assert r2.data["error"]["type"] == "working_file_locked"
                r3 = await c.call_tool("run_aircraft_analysis", {"prompt": "x", "cpacs_path": b}, raise_on_error=False)
                assert r3.data["error"]["type"] == "working_file_locked"
                status = (await c.call_tool("gateway_status", {})).data
                assert status["working_file"] == str(Path(a).resolve())

        asyncio.run(check())
    finally:
        g.TOOLS["su2_run_aero"] = real
    assert ran == [a]


def test_compare_cpacs_files_reads_several_public_files_and_writes_nothing(tmp_path):
    from aircraft_mcp.one_call import compare_cpacs_files

    files = [PUBLIC / "D150_v30.xml", PUBLIC / "canards.xml", PUBLIC / "D250.xml"]
    before = {f: f.stat().st_mtime for f in files}
    out = compare_cpacs_files([str(f) for f in files])
    assert [f.stat().st_mtime for f in files] == list(before.values())
    by_name = {Path(e["cpacs_path"]).name: e for e in out["files"]}
    assert by_name["D150_v30.xml"]["main_wing_span_m"] is not None
    assert len(by_name["D150_v30.xml"]["wings"]) == 3
    assert Path(out["largest_main_wing_span"]["cpacs_path"]).name == "D250.xml"
    refused = compare_cpacs_files([str(tmp_path / "dlr_restricted_case" / "aircraft.xml")])
    assert refused["files"][0]["error"]["type"] == "restricted_data_refused"


def test_compare_is_not_locked_but_a_raw_open_of_a_second_file_is(tmp_path):
    skip = {p for p, _ in SERVERS}
    gw, _, _ = build_gateway(state_dir=tmp_path, skip=skip)
    from aircraft_mcp import run_files
    from aircraft_mcp.middleware import refusal_for

    run_files.claim_working_file(str(PUBLIC / "D150_v30.xml"), "test")
    assert refusal_for("compare_cpacs_files", {"cpacs_paths": [str(PUBLIC / "D250.xml")]}) is None
    raw = refusal_for("tigl_open_cpacs", {"source_type": "path", "source": str(PUBLIC / "D250.xml")})
    assert raw["error"]["type"] == "working_file_locked"
    assert refusal_for("tigl_open_cpacs", {"source_type": "path", "source": str(PUBLIC / "D150_v30.xml")}) is None
    restricted_hit = refusal_for("su2_run_aero", {"cpacs_path": "/data/dlr_restricted/x.xml"})
    assert restricted_hit["error"]["type"] == "restricted_data_refused"


def test_gateway_allocates_its_session_id_and_passes_it_on(tmp_path):
    skip = {p for p, _ in SERVERS}
    gw, _, _ = build_gateway(state_dir=tmp_path, skip=skip)
    sid = os.environ["AIRCRAFT_SESSION_ID"]

    async def check():
        async with Client(gw) as c:
            status = (await c.call_tool("gateway_status", {})).data
            assert Path(status["session_log"]).name == sid
            assert Path(status["output_folder"]).name == sid

    asyncio.run(check())


def test_resolve_finds_a_server_beside_the_interpreter_without_path(monkeypatch, tmp_path):
    """Kiro starts the gateway with a minimal environment; the servers must
    still be found in the gateway's own environment. On Windows the scripts
    carry .exe, which shutil.which handles and a plain path check did not."""
    from aircraft_mcp import server

    env = tmp_path / "env"
    scripts = env / ("Scripts" if os.name == "nt" else "bin")
    scripts.mkdir(parents=True)
    fake = scripts / ("tigl-mcp.exe" if os.name == "nt" else "tigl-mcp")
    fake.write_bytes(b"MZ" if os.name == "nt" else b"#!/bin/sh\n")
    fake.chmod(0o755)
    interpreter = env / ("python.exe" if os.name == "nt" else "bin/python")
    monkeypatch.setattr(sys, "executable", str(interpreter))
    monkeypatch.setattr(sys, "prefix", str(env))
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    assert os.path.normcase(server._resolve("tigl-mcp") or "") == os.path.normcase(
        str(fake)
    )
    assert server._resolve("no-such-server") is None


def test_one_call_tool_progress_text_goes_to_stderr_not_stdout(tmp_path, capsys):
    """On a gateway started over stdio, standard output is the MCP channel. A
    handler that prints a progress line (the CFD adapter does) must not write
    it there. The solver is replaced by a stand-in that prints."""
    import gemma_agent as g

    def stand_in(cpacs_path: str, mach: float | None = None) -> dict:
        print("      Meshing STEP ...")
        return {"CL": 0.1}

    schema = g.TOOLS["su2_run_aero"]["schema"]
    real = g.TOOLS["su2_run_aero"]
    g.tool("su2_run_aero", schema)(stand_in)
    try:
        gw, _, _ = build_gateway(state_dir=tmp_path, skip={p for p, _ in SERVERS})

        async def check():
            async with Client(gw) as c:
                tools = {t.name: t for t in await c.list_tools()}
                props = tools["su2_run_aero"].input_schema["properties"]
                assert {"cpacs_path", "mach"} <= set(props)  # the wrapper keeps the inputs
                capsys.readouterr()
                r = await c.call_tool("su2_run_aero", {"cpacs_path": str(tmp_path / "a.xml")}, raise_on_error=False)
                assert r.data == {"CL": 0.1}

        asyncio.run(check())
    finally:
        g.TOOLS["su2_run_aero"] = real
    out = capsys.readouterr()
    assert "Meshing STEP" not in out.out
    assert "Meshing STEP" in out.err


def test_main_thread_executor_runs_calls_in_order_and_passes_errors_on():
    """The executor behind a gateway served over HTTP: calls submitted from
    another thread run on the thread that drives it, one at a time, in order,
    and an error reaches the caller instead of stopping the loop."""
    import threading

    from aircraft_mcp.one_call import MainThreadExecutor

    ex = MainThreadExecutor()
    ran_on: list[bool] = []
    order: list[int] = []
    got: list[object] = []

    def job(n: int) -> int:
        ran_on.append(threading.current_thread() is threading.main_thread())
        order.append(n)
        if n == 2:
            raise ValueError("two")
        return n * 10

    def submitter() -> None:
        futures = [ex.submit(job, n) for n in (1, 2, 3)]
        for f in futures:
            try:
                got.append(f.result(timeout=10))
            except ValueError as exc:
                got.append(str(exc))

    t = threading.Thread(target=submitter)
    t.start()
    ex.run_until(lambda: not t.is_alive())
    assert order == [1, 2, 3]
    assert got == [10, "two", 30]
    assert ran_on == [True, True, True]


def test_served_over_http_a_slow_one_call_tool_does_not_stop_the_gateway_answering(tmp_path):
    """Served over HTTP, the gateway is built with the main-thread executor
    (aircraft_mcp.__main__). A one-call tool that blocks for a while then runs
    on the main thread, and the gateway still answers another request in the
    meantime. On a stdio gateway the same call holds the event loop, which
    behind a proxy with a 30 s idle timeout lost the answer of a 50 s CFD run
    (2026-11-23). The solver is replaced by a stand-in that sleeps."""
    import threading
    import time

    import gemma_agent as g
    from aircraft_mcp import one_call

    seen: dict[str, object] = {}

    def stand_in(cpacs_path: str, mach: float | None = None) -> dict:
        seen["on_main_thread"] = threading.current_thread() is threading.main_thread()
        time.sleep(0.8)
        seen["handler_done"] = time.monotonic()
        return {"CL": 0.1}

    schema = g.TOOLS["su2_run_aero"]["schema"]
    real = g.TOOLS["su2_run_aero"]
    g.tool("su2_run_aero", schema)(stand_in)
    executor = one_call.MainThreadExecutor()
    one_call.use_executor(executor)
    errors: list[BaseException] = []
    try:
        gw, _, _ = build_gateway(state_dir=tmp_path, skip={p for p, _ in SERVERS})

        async def check():
            async with Client(gw) as c:
                tools = {t.name: t for t in await c.list_tools()}
                props = tools["su2_run_aero"].input_schema["properties"]
                assert {"cpacs_path", "mach"} <= set(props)  # the wrapper keeps the inputs
                slow = asyncio.create_task(
                    c.call_tool("su2_run_aero", {"cpacs_path": str(tmp_path / "a.xml")}, raise_on_error=False)
                )
                await asyncio.sleep(0.2)
                status = (await c.call_tool("gateway_status", {})).data
                seen["status_answered"] = time.monotonic()
                seen["working_file_during_the_call"] = status["working_file"]
                seen["result"] = (await slow).data

        def client_thread() -> None:
            try:
                asyncio.run(check())
            except BaseException as exc:  # shown by the main thread below
                errors.append(exc)

        t = threading.Thread(target=client_thread)
        t.start()
        executor.run_until(lambda: not t.is_alive())
    finally:
        one_call.use_executor(None)
        g.TOOLS["su2_run_aero"] = real
    if errors:
        raise errors[0]
    assert seen["on_main_thread"] is True
    assert seen["result"] == {"CL": 0.1}
    assert seen["status_answered"] < seen["handler_done"]
    assert seen["working_file_during_the_call"] == str((tmp_path / "a.xml").resolve())


def test_hand_off_names_the_missing_local_model(monkeypatch, tmp_path):
    """Without Ollama the agent script stops at its first model call. The
    hand-off must then say that the local model is what is missing (in the
    container, which has no model inside, it used to say only "incomplete").
    The agent script is replaced by a stand-in process result that carries
    the script's real last line for that case."""
    import subprocess as sp

    from aircraft_mcp import local_agent

    (tmp_path / "a.xml").write_text("<cpacs/>")
    (tmp_path / "agent-mcp").mkdir()
    (tmp_path / "agent-mcp" / "hybrid_agent.py").write_text("")
    monkeypatch.setattr(local_agent, "project_root", lambda: tmp_path)

    def stopped(stderr: str):
        def run(cmd, **kwargs):
            return sp.CompletedProcess(cmd, 1, stdout="--- Turn 1 [planner=gemma4:e4b] ---\n", stderr=stderr)
        return run

    no_ollama = (
        "ConnectionError: Failed to connect to Ollama. Please check that Ollama is "
        "downloaded, running and accessible. https://ollama.com/download"
    )
    monkeypatch.setattr(local_agent.subprocess, "run", stopped(no_ollama))
    out = local_agent.run_local_agent("x", str(tmp_path / "a.xml"))
    assert out["error"]["type"] == "missing_dependency"
    assert "Ollama did not answer" in out["error"]["message"]
    assert "ollama.com/download" in out["error"]["message"]
    assert out["completed"] is False

    monkeypatch.setattr(local_agent.subprocess, "run", stopped("ollama._types.ResponseError: model 'gemma4:e4b' not found (status code: 404)"))
    out = local_agent.run_local_agent("x", str(tmp_path / "a.xml"))
    assert out["error"]["type"] == "missing_dependency"
    assert "ollama pull gemma4:e4b" in out["error"]["message"]

    # Any other early stop keeps the general answer, now with the script's last lines.
    monkeypatch.setattr(local_agent.subprocess, "run", stopped("ValueError: something else"))
    out = local_agent.run_local_agent("x", str(tmp_path / "a.xml"))
    assert out["error"]["type"] == "agent_incomplete"
    assert "something else" in out["stderr_tail"]


def test_one_call_tool_puts_back_the_stop_signal_handler_a_solver_library_removed(tmp_path):
    """The mesher resets SIGTERM to the default action when it runs, behind
    Python's back. In the container the gateway is process 1, which the
    kernel does not stop on a default-action signal, so after one CFD call it
    could no longer be stopped (2026-11-23). The stand-in does what the
    mesher does; afterwards the process must catch SIGTERM again."""
    import ctypes
    import signal

    import pytest

    if not hasattr(signal, "SIGTERM") or sys.platform == "win32":
        pytest.skip("POSIX signals only")
    import gemma_agent as g

    libc = ctypes.CDLL(None)
    libc.signal.restype = ctypes.c_void_p
    libc.signal.argtypes = [ctypes.c_int, ctypes.c_void_p]

    def c_level_handler() -> int | None:
        current = libc.signal(signal.SIGTERM, None)  # reading it swaps in the default,
        libc.signal(signal.SIGTERM, current)         # so put it straight back
        return current

    def stand_in(cpacs_path: str, mach: float | None = None) -> dict:
        libc.signal(signal.SIGTERM, None)  # as the mesher does: default action, set from C
        return {"CL": 0.1}

    schema = g.TOOLS["su2_run_aero"]["schema"]
    real = g.TOOLS["su2_run_aero"]
    g.tool("su2_run_aero", schema)(stand_in)
    before = signal.signal(signal.SIGTERM, lambda signum, frame: None)
    try:
        assert c_level_handler() not in (None, 0)
        gw, _, _ = build_gateway(state_dir=tmp_path, skip={p for p, _ in SERVERS})

        async def check():
            async with Client(gw) as c:
                r = await c.call_tool("su2_run_aero", {"cpacs_path": str(tmp_path / "a.xml")}, raise_on_error=False)
                assert r.data == {"CL": 0.1}

        asyncio.run(check())
        assert c_level_handler() not in (None, 0), "SIGTERM was left at the default action"
    finally:
        g.TOOLS["su2_run_aero"] = real
        signal.signal(signal.SIGTERM, before)
