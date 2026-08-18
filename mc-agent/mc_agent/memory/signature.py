# mc-agent/mc_agent/memory/signature.py
_SLUG_PROMPT = (
    "Reduce the following to a short lowercase_snake_case slug identifying its "
    "core intent, no more than 5 words, no punctuation besides underscores. "
    "Respond with only the slug.\n\n{text}"
)


def normalize_goal(client, goal: str) -> str:
    return client.chat([{"role": "user", "content": _SLUG_PROMPT.format(text=goal)}]).strip()


def normalize_approach(client, approach: str) -> str:
    return client.chat([{"role": "user", "content": _SLUG_PROMPT.format(text=approach)}]).strip()
