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
