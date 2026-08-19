"""Tests for the runnable entrypoint's wiring (mc_agent/__main__.py).

These deliberately do NOT start the blocking stdio server loop -- they prove the
pieces Hermes needs (LeafClient + migrated DB + OmniRouteClient -> Director ->
MCP server) construct and connect without error, which is what was previously
impossible because nothing constructed them at all.
"""

import mc_agent.__main__ as entrypoint
from mc_agent.director import Director
from mc_agent.leaf_client import LeafClient
from mc_agent.omniroute_client import OmniRouteClient
from mc_agent.reflex import ReflexRunner


def test_build_director_wires_the_three_real_dependencies(tmp_path):
    # start_leaf=False keeps this a unit test: no Node subprocess, no live
    # Minecraft connection. Everything else is the real object.
    director, leaf, _runner = entrypoint.build_director(
        db_path=tmp_path / "memory.db", start_leaf=False
    )

    assert isinstance(director, Director)
    assert isinstance(leaf, LeafClient)
    assert director._leaf is leaf
    assert isinstance(director._omniroute, OmniRouteClient)

    # Migrations ran: the four spec'd stores exist on the connection the
    # Director will actually write through.
    tables = {
        row[0]
        for row in director._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert {"episodes", "facts", "skills", "failures"} <= tables


def test_build_director_output_is_accepted_by_build_server(tmp_path):
    """The whole point of the entrypoint: this Director must be servable."""
    director, _leaf, _runner = entrypoint.build_director(
        db_path=tmp_path / "memory.db", start_leaf=False
    )

    server = entrypoint.build_server(director)

    assert server.get_request_handler("tools/list") is not None
    assert server.get_request_handler("tools/call") is not None
    # The initialization options the stdio loop passes to server.run() must be
    # constructible, since a failure there would only surface at runtime.
    assert server.create_initialization_options().server_name == "mc-agent"


def test_main_is_callable_and_serve_is_async():
    import inspect

    assert callable(entrypoint.main)
    assert inspect.iscoroutinefunction(entrypoint._serve)


def test_build_director_constructs_a_reflex_runner_wired_to_leaf_and_director(tmp_path):
    """Finding 2 of the review: the safety layer existed but nothing ever
    constructed it. The entrypoint must wire a ReflexRunner over the same
    leaf and director."""
    director, leaf, runner = entrypoint.build_director(
        db_path=tmp_path / "memory.db", start_leaf=False
    )
    assert isinstance(runner, ReflexRunner)
    assert runner._leaf is leaf
    assert runner._director is director
    # start_leaf=False means no Node subprocess: the runner must NOT be
    # ticking (each tick would spawn Node via LeafClient's auto-respawn).
    assert runner._thread is None


def test_reflex_runner_exposes_no_stop_to_wire_into_mcp():
    """Spec section 4: reflex is never stoppable, including via the stop MCP
    tool. Guard the API surface so nobody can wire a stop by accident."""
    assert not hasattr(ReflexRunner, "stop")
    assert not hasattr(ReflexRunner, "close")


def test_main_latches_leaf_shutdown_with_close(monkeypatch):
    """Review issue 8: main()'s finally used to call leaf.stop(), which raced
    the unstoppable reflex thread -- its next tick respawned Node just before
    process exit, orphaning a ghost player. main() must use leaf.close(),
    which stops AND latches so any late reflex call is refused."""
    calls = []

    class FakeLeaf:
        def close(self):
            calls.append("close")

        def stop(self):  # pragma: no cover - must NOT be the shutdown path
            calls.append("stop")

    monkeypatch.setattr(entrypoint, "build_director",
                        lambda: (object(), FakeLeaf(), object()))
    monkeypatch.setattr(entrypoint, "build_server", lambda director: object())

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
