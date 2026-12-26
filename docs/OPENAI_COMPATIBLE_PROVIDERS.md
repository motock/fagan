# OpenAI-compatible providers (operator-declared)

An operator can add a provider that speaks OpenAI's Chat Completions protocol
(`POST <base_url>/chat/completions`), such as OpenRouter or a company gateway,
by declaring it in `model_registry.json`. Only the deployment operator can do
this. A team, plan, story, role or request cannot declare a provider or change
its host.

The built-in `openai` provider is unchanged. It keeps its fixed host and the
Responses API described in [DEPLOY_STANDALONE.md](DEPLOY_STANDALONE.md). An
OpenAI-compatible provider uses Chat Completions only.

## Declare the provider in the registry

```json
{
  "providers": {
    "openrouter": {
      "kind": "openai_compatible",
      "display_name": "OpenRouter",
      "base_url": "https://openrouter.ai/api/v1",
      "models": {
        "gpt-4o-mini": { "tag": "openai/gpt-4o-mini", "class": "capable" }
      }
    }
  }
}
```

The entry contains no API key. Each team's key is a per-namespace credential
(see [Credentials](#credentials)).

| Field | Required | Rule |
|---|---|---|
| `providers.<name>` | yes | The name is 2-31 characters from `a-z`, `0-9` and `_`, starts with a letter, and is not a built-in provider name (for example `openai`, `ollama`). |
| `kind` | yes | Must be `"openai_compatible"`. An entry without `kind` is not treated as a compatible provider. |
| `base_url` | yes | `https://<host>[:port]<path>`. No query, fragment, userinfo or whitespace. The port is omitted or `443`. The path, such as `/api/v1`, has no trailing slash. At most 200 characters. `/chat/completions` is appended to it. |
| `display_name` | no | 1-40 characters with no control characters. Defaults to the name. |
| `models.<key>.tag` | yes | The model name sent to the provider. It may contain `/`, as in `openai/gpt-4o-mini`. |
| `models.<key>.class` | no | `"capable"` or `"on-device"`, the strength class used by dispatch rules. |
| `models.<key>.input_usd_per_mtok` | no | A finite number of 0 or more: US dollars per million input tokens. |
| `models.<key>.output_usd_per_mtok` | no | A finite number of 0 or more: US dollars per million output tokens. |

Plans and roles name a model by its `<key>`. A price left out of the registry
makes that side's cost unknown, not zero. Models are declared here by hand:
the provider's model list is not fetched.

A malformed entry stops the registry from loading, and the error names the
entry (for example `providers.openrouter.base_url`). It never repeats the
value, because a URL can carry a credential.

## Credentials

The key for a provider named `<name>` is the per-namespace credential
`<name>_api_key`, with purpose `model`. For the example above that is
`openrouter_api_key`. A team sets it like any other per-namespace credential.
Its value is never logged, audited or returned in an error.

## Base URL: operator only

The base URL decides which host receives the team's key, so only the operator
sets it.

- A declaration in the loaded `model_registry.json` is the only source for a
  name it declares.
- A plan, story, role, request or `PIPELINE_LOCAL_ENDPOINT*` value cannot change
  the host.
- Every call checks `https` and a public address before any request is sent.
  A name that resolves to a private, loopback, link-local or metadata address
  is refused, and nothing is sent to it.

## Hosted jobs

A hosted job runs with the image's own registry, so it may not declare the
provider. The operator can then configure one provider with two job variables:

- `PIPELINE_OPENAI_COMPATIBLE_PROVIDER=<name>`: the provider name.
- `PIPELINE_OPENAI_COMPATIBLE_BASE_URL=<base url>`: the base URL, under the same
  syntax rule as the registry.

These variables are used only when the loaded registry does not declare `<name>`.
A registry declaration always wins over them. For the default namespace, the key
then comes from the environment variable `OPENAI_COMPATIBLE_API_KEY`, and only
while `PIPELINE_OPENAI_COMPATIBLE_PROVIDER` names that provider. Other names do
not read the environment. A non-default namespace never reads the environment.

An operator who runs a model relay names its origin in
`PIPELINE_MODEL_RELAY_ORIGIN`. A base URL on that exact origin may use plain
`http` and a private address; every other base URL keeps the rules above.

Setting `PIPELINE_OPENAI_COMPATIBLE_BASE_URL` sends that provider's key to that
host, so it is an operator decision for the whole deployment.

## Not in this release

- Listing a provider's models (`/v1/models`). Models are declared in the registry.
- The Responses API for compatible providers. Only the built-in `openai`
  provider uses it.
