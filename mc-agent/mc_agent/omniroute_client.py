"""Client for the local OmniRoute LLM gateway.

mc-agent is no longer an agent and makes no planning calls; this client
survives for exactly one purpose: signature normalization in the failure
index (memory/signature.py turns free-text goal/approach labels into stable
slugs so semantically-equivalent phrasings hit the same failure rows). It is
the smallest thing that serves that -- 30 lines over the OpenAI-compatible
SDK with an explicit timeout and one retry.
"""

from openai import OpenAI

from mc_agent.config import OMNIROUTE_BASE_URL, OMNIROUTE_TIMEOUT, FAST_MODEL


class OmniRouteCallFailed(Exception):
    pass


class OmniRouteClient:
    def __init__(self, base_url: str = OMNIROUTE_BASE_URL, api_key: str = "not-needed",
                 timeout: float = OMNIROUTE_TIMEOUT):
        # Explicit request timeout: the SDK default lets a hung gateway
        # stall a single request for minutes. A local gateway that hasn't
        # answered in OMNIROUTE_TIMEOUT seconds is down, not slow.
        self._client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout)

    def chat(self, messages: list[dict], model: str = FAST_MODEL) -> str:
        # OmniRoute already fails over across its own provider pool internally
        # (per the spec, Section 6) — a failure that reaches us here means that
        # whole fallback chain came up empty. One retry covers a transient
        # local hiccup; beyond that it's a hard error for the caller (the MCP
        # layer turns it into a readable is_error result for Hermes).
        last_exc: Exception | None = None
        for _ in range(2):
            try:
                response = self._client.chat.completions.create(model=model, messages=messages)
                return response.choices[0].message.content
            except Exception as exc:  # noqa: BLE001 - deliberately broad, see comment above
                last_exc = exc
        raise OmniRouteCallFailed(f"OmniRoute chat call failed after retry: {last_exc}")
