from mc_agent.omniroute_client import OmniRouteClient


def test_chat_returns_text_from_local_omniroute():
    client = OmniRouteClient()
    reply = client.chat([{"role": "user", "content": "Reply with exactly: PONG"}])
    assert isinstance(reply, str)
    assert len(reply) > 0
