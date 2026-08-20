# OmniRoute setup

OmniRoute is the LLM gateway. Hermes asks it for one model id; it picks a real
provider and falls back when one is rate-limited.

You need it running on `127.0.0.1:20128` before Hermes can think.

## 1. Install and start

```bash
omniroute serve          # foreground
omniroute stop           # stop it
```

The dashboard is at <http://localhost:20128/login>. You only need it for the
UI — everything below is done from the terminal.

## 2. Get an API key for the management API

```bash
omniroute keys
```

Copy the key. Every command below uses it:

```bash
export OR_KEY=sk-...
```

## 3. Add providers

Without providers you run on OmniRoute's shared anonymous pool, which is
heavily rate-limited — you will see 429s within minutes.

Free tiers that reset daily are enough. Get keys from
[Groq](https://console.groq.com), [Mistral](https://console.mistral.ai),
[OpenRouter](https://openrouter.ai/keys), then:

```bash
curl -s -X POST http://localhost:20128/api/providers \
  -H "Authorization: Bearer $OR_KEY" -H "Content-Type: application/json" \
  -d '{"provider":"groq","name":"Groq","apiKey":"gsk_..."}'
```

Repeat with `"provider":"mistral"` and `"provider":"openrouter"`.

Check they work:

```bash
omniroute providers test-all
```

## 4. Build a fallback ladder

One provider is a single point of failure: when its daily quota runs out, the
turn fails. A combo chains several under one model id, and OmniRoute walks the
list.

```bash
# create it
curl -s -X POST http://localhost:20128/api/combos \
  -H "Authorization: Bearer $OR_KEY" -H "Content-Type: application/json" \
  -d '{"name":"mc-agent"}'
# note the returned "id", then fill in the ladder (PUT, not PATCH)
curl -s -X PUT http://localhost:20128/api/combos/<id> \
  -H "Authorization: Bearer $OR_KEY" -H "Content-Type: application/json" \
  -d '{"strategy":"priority","models":[
        {"provider":"groq","model":"openai/gpt-oss-120b"},
        {"provider":"mistral","model":"mistral-medium-2508"},
        {"provider":"openrouter","model":"z-ai/glm-5.2:free"},
        {"provider":"openrouter","model":"nvidia/nemotron-3-super-120b-a12b:free"}]}'
```

The combo becomes a model id: point Hermes at `mc-agent` (see
[hermes.md](hermes.md)).

## Choosing models

Two things matter for this workload, in this order.

**1. Does it know Minecraft block ids?** Ask a candidate to find oak logs and
look at the tool call it produces:

```bash
curl -s http://localhost:20128/v1/chat/completions \
  -H "Content-Type: application/json" -d '{"model":"<id>",
   "messages":[{"role":"user","content":"Find oak logs within 32 blocks."}],
   "tools":[{"type":"function","function":{"name":"find_blocks",
     "parameters":{"type":"object","properties":{"names":{"type":"string"}},
     "required":["names"]}}}]}' | python3 -m json.tool | grep arguments
```

`oak_log` or `minecraft:oak_log` are both fine — the leaf accepts either.
`"oak logs"` is not, and that model will find nothing.

**2. Latency.** Every action costs a round-trip. Measured on this workload:
Groq `gpt-oss-120b` ~1s, Mistral medium ~0.9s, the free anonymous pool ~8s
with frequent 429s.

## Troubleshooting

**429s.** You have no providers configured. `omniroute providers list` will say
so. Add one.

**`EADDRINUSE` on start.** Something already holds 20128. `omniroute stop`
first; if it persists, `sudo fuser -k 20128/tcp`.

**402 from an OpenRouter model.** That model is paid and the account has no
credits. Use one tagged `:free`.

**Keys.** Anything pasted into a terminal or a chat is exposed — rotate at the
provider and re-`POST` the connection.
