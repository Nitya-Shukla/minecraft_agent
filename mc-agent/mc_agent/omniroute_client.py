from openai import OpenAI

from mc_agent.config import OMNIROUTE_BASE_URL, FAST_MODEL


class OmniRouteCallFailed(Exception):
    pass


class OmniRouteClient:
    def __init__(self, base_url: str = OMNIROUTE_BASE_URL, api_key: str = "not-needed"):
        self._client = OpenAI(base_url=base_url, api_key=api_key)

    def chat(self, messages: list[dict], model: str = FAST_MODEL) -> str:
        # OmniRoute already fails over across its own provider pool internally
        # (per the spec, Section 6) — a failure that reaches us here means that
        # whole fallback chain came up empty. One retry covers a transient local
        # hiccup; beyond that it's a hard error for the caller (Director) to
        # mark the current step 'blocked' rather than loop forever.
        last_exc: Exception | None = None
        for _ in range(2):
            try:
                response = self._client.chat.completions.create(model=model, messages=messages)
                return response.choices[0].message.content
            except Exception as exc:  # noqa: BLE001 - deliberately broad, see comment above
                last_exc = exc
        raise OmniRouteCallFailed(f"OmniRoute chat call failed after retry: {last_exc}")
