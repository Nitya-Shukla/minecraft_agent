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


def test_build_director_wires_the_three_real_dependencies(tmp_path):
    # start_leaf=False keeps this a unit test: no Node subprocess, no live
    # Minecraft connection. Everything else is the real object.
    director, leaf = entrypoint.build_director(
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
    director, _leaf = entrypoint.build_director(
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
