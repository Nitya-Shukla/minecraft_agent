import pytest

from mc_agent.omniroute_client import OmniRouteClient


# This makes a real network call to the local OmniRoute gateway, which in turn
# calls a live LLM provider. It belongs in the same "needs live infrastructure"
# tier as the Minecraft integration tests, not in the default unit run: without
# the marker, a plain `pytest` burns a real LLM request (and fails outright when
# the gateway isn't up).
@pytest.mark.integration
def test_chat_returns_text_from_local_omniroute():
    client = OmniRouteClient()
    reply = client.chat([{"role": "user", "content": "Reply with exactly: PONG"}])
    assert isinstance(reply, str)
    assert len(reply) > 0


def test_client_configures_an_explicit_request_timeout():
    """Review issue 8: without an explicit timeout, a hung gateway stalls a
    planning turn for the SDK default (minutes) x 2 attempts x the failure
    budget. The client must carry config.OMNIROUTE_TIMEOUT."""
    from mc_agent import config

    client = OmniRouteClient()
    assert client._client.timeout == config.OMNIROUTE_TIMEOUT


def test_timeout_is_overridable_per_client():
    client = OmniRouteClient(timeout=5.0)
    assert client._client.timeout == 5.0
