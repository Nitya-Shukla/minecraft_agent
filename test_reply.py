from mc_agent.omniroute_client import OmniRouteClient

client = OmniRouteClient()
reply = client.chat([{"role": "user", "content": "Reply with exactly: PONG"}])
print("Reply type:", type(reply))
print("Reply length:", len(reply))
print("Actual reply text:")
print(repr(reply))
