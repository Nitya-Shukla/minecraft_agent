"""Tests for the runnable entrypoint's wiring (mc_agent/__main__.py).

These deliberately do NOT start the blocking stdio server loop -- they prove
the pieces Hermes needs (LeafClient + migrated DB + OmniRouteClient +
ReflexEventLog -> ToolDeps -> MCP server, with the ReflexRunner over the same
leaf and log) construct and connect without error.
"""

import mc_agent.__main__ as entrypoint
from mc_agent.leaf_client import LeafClient
from mc_agent.mcp_server import ToolDeps
from mc_agent.omniroute_client import OmniRouteClient
from mc_agent.reflex import ReflexEventLog, ReflexRunner


def test_build_deps_wires_the_real_dependencies(tmp_path):
    # start_leaf=False keeps this a unit test: no daemon spawn/connect, no
    # live Minecraft connection. Everything else is the real object.
    deps, leaf, runner = entrypoint.build_deps(
        db_path=tmp_path / "memory.db", start_leaf=False
    )

    assert isinstance(deps, ToolDeps)
    assert isinstance(leaf, LeafClient)
    # Shared-daemon mode: the leaf client talks to the Unix socket that the
    # Hermes chat plugin shares (one bot acts AND talks), not a private
    # stdio subprocess.
    from mc_agent.config import LEAF_SOCKET_PATH
    assert leaf._socket_path == LEAF_SOCKET_PATH
    assert deps.leaf is leaf
    assert isinstance(deps.omniroute, OmniRouteClient)
    assert isinstance(deps.reflex_log, ReflexEventLog)

    # Migrations ran on the connection the tools will actually use: the kept
    # stores exist, the Hermes-replaced ones do not.
    tables = {
        row[0]
        for row in deps.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert {"failures", "signature_cache"} <= tables
    assert not {"episodes", "facts", "skills"} & tables


def test_build_deps_output_is_accepted_by_build_server(tmp_path):
    """The whole point of the entrypoint: these deps must be servable."""
    deps, _leaf, _runner = entrypoint.build_deps(
        db_path=tmp_path / "memory.db", start_leaf=False
    )

    server = entrypoint.build_server(deps)

    assert server.get_request_handler("tools/list") is not None
    assert server.get_request_handler("tools/call") is not None
    # The initialization options the stdio loop passes to server.run() must be
    # constructible, since a failure there would only surface at runtime.
    assert server.create_initialization_options().server_name == "mc-agent"


def test_main_is_callable_and_serve_is_async():
    import inspect

    assert callable(entrypoint.main)
    assert inspect.iscoroutinefunction(entrypoint._serve)


def test_build_deps_constructs_a_reflex_runner_wired_to_leaf_and_log(tmp_path):
    """The safety layer must be constructed by the entrypoint, over the same
    leaf the tools use, feeding the same event log get_status reads."""
    deps, leaf, runner = entrypoint.build_deps(
        db_path=tmp_path / "memory.db", start_leaf=False
    )
    assert isinstance(runner, ReflexRunner)
    assert runner._leaf is leaf
    assert runner._observer is deps.reflex_log
    # start_leaf=False means no Node subprocess: the runner must NOT be
    # ticking (each tick would spawn Node via LeafClient's auto-respawn).
    assert runner._thread is None


def test_reflex_runner_exposes_no_stop_to_wire_into_mcp():
    """Spec section 4: reflex is never stoppable. Guard the API surface so
    nobody can wire a stop by accident."""
    assert not hasattr(ReflexRunner, "stop")
    assert not hasattr(ReflexRunner, "close")


def test_main_latches_leaf_shutdown_with_close(monkeypatch):
    """main()'s finally must call leaf.close(), which stops AND latches, so
    the unstoppable reflex thread's next tick cannot respawn Node just before
    process exit and orphan a ghost player."""
    calls = []

    class FakeLeaf:
        def close(self):
            calls.append("close")

        def stop(self):  # pragma: no cover - must NOT be the shutdown path
            calls.append("stop")

    monkeypatch.setattr(entrypoint, "build_deps",
                        lambda: (object(), FakeLeaf(), object()))
    monkeypatch.setattr(entrypoint, "build_server", lambda deps: object())

    async def fake_serve(server):
        return None

    monkeypatch.setattr(entrypoint, "_serve", fake_serve)

    entrypoint.main()

    assert "close" in calls, "main() must latch shutdown via leaf.close()"
    assert "stop" not in calls


def test_leaf_client_close_exists_and_latches():
    """The latch itself is tested in test_leaf_client.py; here we only guard
    that the real LeafClient still exposes it (main() depends on it)."""
    assert callable(getattr(LeafClient, "close", None))


def test_build_deps_survives_a_leaf_that_cannot_start(tmp_path, monkeypatch):
    """Spec section 6 promises auto-reconnect with backoff for 'Minecraft
    server down' -- but a LeafError out of leaf.start() used to kill main()
    outright, so starting Hermes before Paper left the Minecraft tools absent
    until someone restarted the gateway. Startup must catch the failure, log
    it, and serve anyway: call() reconnects with backoff on demand."""
    from mc_agent.leaf_client import LeafError

    class DownLeaf:
        def __init__(self, *args, **kwargs):
            self._socket_path = kwargs.get("socket_path")

        def start(self):
            raise LeafError("could not connect to mc-leaf daemon within 10.0s")

        def call(self, *args, **kwargs):
            raise LeafError("leaf down, retrying in 4.0s")

        def close(self):
            pass

    monkeypatch.setattr(entrypoint, "LeafClient", DownLeaf)
    deps, leaf, runner = entrypoint.build_deps(
        db_path=tmp_path / "memory.db", start_leaf=True
    )
    try:
        assert isinstance(leaf, DownLeaf)
        # The tool surface still builds and serves over the down leaf...
        server = entrypoint.build_server(deps)
        assert server.get_request_handler("tools/call") is not None
        # ...and the safety layer is ticking regardless (its calls fail fast
        # against the backoff until the daemon comes up).
        assert runner.is_alive()
    finally:
        runner._shutdown_for_tests()
