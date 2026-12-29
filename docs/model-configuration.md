# Model Configuration

Mozaiks OSS defaults to Google `gemini-3.8-flash` for workflow execution and
the shipped refinement profiles. The base package includes the Google SDK;
`mozaiks[gemini]` remains a supported installation alias. Existing operator configuration and stored model
records remain authoritative; upgrading does not rewrite them.

## Local OSS setup

Follow [Getting Started’s source install](getting-started.md#1-install), then
configure the workspace `.env`:

```dotenv
LLM_PRIMARY_API_TYPE=google
LLM_PRIMARY_MODEL=gemini-3.8-flash
GEMINI_API_KEY=your-key
```

Create a key in [Google AI Studio](https://aistudio.google.com/api-keys).
`GOOGLE_API_KEY` is also supported. Keep credential values out of tracked files.

As verified on November 10, 2026, Google's stable `gemini-3.8-flash` model
supports structured outputs and function calling, with no announced shutdown
date. See the [model reference](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash)
and [model lifecycle](https://ai.google.dev/gemini-api/docs/deprecations).

An eligible Free Tier project can make supported Gemini calls within its quota.
Google lists standard `gemini-3.8-flash` input and output as free on this tier.
For a free-only Studio setup, use that project's key and leave `OPENAI_API_KEY`
and `LLM_PRIMARY_API_KEY` unset: Studio offers only models whose provider key is
configured. Use a paid project only if you accept its usage charges.
Check your [active model limits](https://aistudio.google.com/rate-limit),
[Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.8-flash) and
[Google's billing guide](https://ai.google.dev/gemini-api/docs/billing).

On December 12, 2026, one Free Tier project reported a daily limit of 20 requests
for `gemini-3.8-flash`. In a separate December 7–9, 2026 sample, 13 validated
Factory builds logged 26–48 model requests each (median 33). These counts are
lower bounds because the logs omitted calls carrying tools. A full build has
not been verified within that 20-request quota. Mozaiks stops a build on a
long-lived quota refusal like the one this project received. Wait for that
project's model quota to reset before trying it again.
[Quota observation](https://github.com/BlocUnited-LLC/mozaiks/issues/1198#issuecomment-7657169359) ·
[Build counts](https://github.com/BlocUnited-LLC/mozaiks/pull/1274) ·
[Google's rate limits](https://ai.google.dev/gemini-api/docs/rate-limits).

Google may use unpaid-service inputs and outputs to improve its products,
including human review. Use non-sensitive examples with the free tier.
Google's terms require paid services for API clients made available to users in
the EEA, Switzerland, or UK. Check the current [API terms](https://ai.google.dev/gemini-api/terms)
before sending private source code or user data. A free tier in an app's own
subscription plans does not make its provider API requests free.

## Workflow and general assistant requests

The environment selects the runtime provider and model with
`LLM_PRIMARY_API_TYPE` and `LLM_PRIMARY_MODEL`. The latter takes precedence over
the `DEFAULT_LLM_MODEL` model override. A provider list stored in MongoDB (the
first document in the `LLMConfig` collection of the `mozaiksai` database)
overrides the environment for every app on that host unless
`MOZAIKS_LLM_CONFIG_SKIP_MONGO=1` is set. These runtime settings serve the Ask
assistant and workflow chats; Factory builds and refinements started in Studio
use the [Studio models](#studio-models) instead. The `llm.provider` and
`llm.model` fields written to `app/config/ai.json` by `onboard` are display
metadata, not runtime model selectors.

For Gemini workflow requests, `LLM_GEMINI_THINKING_LEVEL` optionally selects
`low`, `medium`, or `high`. When unset, the provider's default applies. A
stored provider entry's `thinking_level` takes precedence over the environment
setting. The selected Gemini model must support the requested level; for
example, Gemini 3.8 Flash supports all three. This option does not change
`LLM_MAX_TOKENS`, which limits the provider's generated output, including
thinking tokens.

OpenAI remains available with `LLM_PRIMARY_API_TYPE=openai`, an explicit
`LLM_PRIMARY_MODEL`, and `OPENAI_API_KEY`. Supported OpenAI models can opt into
`LLM_USE_RESPONSES_API=true` and `LLM_REASONING_EFFORT=low`; these settings are
provider-specific and should be omitted for Google. For Anthropic, install the
`anthropic` extra (`python -m pip install -e ".[anthropic]"` in a source
checkout), select `anthropic`, and set `ANTHROPIC_API_KEY` with an explicit
model. Provider/model capabilities must match the workflow's tools and
structured-output requirements.

### Choosing a model in a workflow chat

Open **AI model** in the workflow composer to select a model for subsequent
replies. Reopening the conversation restores the selection. Choose **Workflow
default** to use the runtime default again. The full chat page, `WorkflowChat`,
and the inline or floating `MozaiksEmbed` widget use the same control when the
serving app has not hidden it with `chat.show_model_picker`. It
appears when two or more models are available, when the saved choice is no
longer available, or when one model is available but it is neither the saved
choice nor the workflow default. In that last case, select the available model
before replies use it. When the one available model is already the one in
effect, the control stays hidden.

The **AI model** options come from the runtime's configured providers. For an
environment using OpenAI, for example, `LLM_PRIMARY_MODEL=gpt-4o-mini` and
`LLM_FALLBACK_MODELS=gpt-4.1-mini` make two models available with the configured
OpenAI credential. The primary model remains the default. A runtime that loads
its provider list from MongoDB uses those entries instead.

Change models before the workflow starts or when it is waiting for your next
message. If a tool interaction is open, finish it first. If the host removes a
saved model, choose another available model or **Workflow default** and resend
your message. If a provider is removed while saved agent work is unfinished, the
host operator can restore that provider so the turn can finish. Switching models
preserves the chat history and its artifacts.

The choice applies to the agents answering in that workflow. Background jobs
with their own model configuration continue to use it. Factory builds and
refinements retain the model bound to their run. See the
[Studio model settings](guides/configs/refinement.md#studio-ai-models).

A new build from **My Apps** uses the same workspace policy as the Studio build picker.
If Gemini is unavailable and the workspace has no available default, choose a model
before the build opens. Project Documents, Settings, and the App Workbench offer
the same choice when preparing a new edit. The selection applies to that edit.

An embedded `WorkflowChat` can opt into `chooseRunModel`. Its composer offers
the workspace's allowed and configured [Studio models](#studio-models) when the
app's picker is visible. When hidden, it uses the effective configured default;
if none is available, configure one before starting.
Gemini is the built-in default. When the picker is visible and OpenAI is the
only available model, choose it before starting if the workspace still
defaults to Gemini. The authenticated start request carries
the chosen model ID, and the runtime binds it before any agents execute. Refreshing or
reconnecting displays that model in the composer. Starting a new conversation
allows a new selection. Restore the configured provider if it becomes
unavailable during an active run.

## Studio models

Studio offers two model choices for Factory builds, refinements, and
`chooseRunModel`: `gemini` and `openai`. Builds, chats, and workspace settings
store only these IDs. Environment variables select the provider model, label,
and request options behind each ID. When they are unset, Studio uses the
defaults below. The `gemini` choice is the Studio default when available,
unless a workspace administrator saves another default under **AI models** or
`model_override` in `app/config/refinement_policy.yaml` selects `openai`.
Google applies the billing tier of the project that owns the key.

| Variable | Default | Purpose |
| --- | --- | --- |
| `MOZAIKS_STUDIO_GEMINI_MODEL` | `gemini-3.8-flash` | Google model for `gemini` |
| `MOZAIKS_STUDIO_OPENAI_MODEL` | `gpt-6-luna` | OpenAI model for `openai` |
| `MOZAIKS_STUDIO_GEMINI_LABEL`, `MOZAIKS_STUDIO_OPENAI_LABEL` | Derived from the model | Name shown in Studio |
| `MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API` | `true` for `gpt-6-luna`, otherwise unset | `true` selects the OpenAI Responses API |
| `MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT` | `medium` for `gpt-6-luna`, otherwise unset | `none`, `low`, `medium`, `high`, `xhigh`, or `max` |

OpenAI hosted web search is off by default. A self-hosted operator can set
`MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH=1` for direct Responses workflows that
declare `web_search: true`. [OpenAI bills each search separately](https://developers.openai.com/api/docs/pricing/#tools).
The token wallet does not cap those fees. Leave this setting unset when a
hard spending limit is required.

The capped journey gateway always excludes hosted search. Responses also
excludes `web_fetch`. Dedicated Chat Completions search models are rejected
because they search automatically. Raw request overrides cannot enable
hosted search. Existing local functions stay available.

GPT-6 Luna is a reasoning model, so the `openai` choice uses the Responses API
with medium reasoning effort and sends no temperature. Each variable overrides
only its own default. Request options default only for GPT-6 Luna; another
model has none unless you set them. To use GPT-6 Luna with high effort:

```dotenv
MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT=high
```

Without a label variable, Studio shows Gemini 3.8 Flash or GPT-6 Luna for those
models and the model ID for other supported models. Provider keys
resolve as before, for example `GEMINI_API_KEY` for `gemini` and
`OPENAI_API_KEY` for `openai`. The model must support the workflow's tools,
structured outputs, and the reasoning effort you set. Not every model accepts
every effort.

`LLM_PRIMARY_MODEL`, `DEFAULT_LLM_MODEL`, `LLM_USE_RESPONSES_API`, and
`LLM_REASONING_EFFORT` do not apply to these choices. When a refinement uses a
Studio model, that model's provider, model ID and OpenAI request options replace
the refinement profile's. A profile that already names the same provider, model
and API keeps its transport settings, such as `max_output_tokens`,
`thinking_level`, `base_url` and retry limits; its other settings are dropped.

A model ID starts with a letter or digit and may contain letters, digits, `.`,
`_`, `:`, and `-`, up to 128 characters. If a value is invalid, or names a model
Mozaiks no longer accepts, such as `gpt-5-nano` or a dedicated search model, the
runtime does not start and reports the variable's name. Studio never replaces a
value you set with its default.

Chats and builds store the ID, not the model. A chat or build bound to `openai`
resumes with the model that `openai` is configured to use when it resumes, so
changing `MOZAIKS_STUDIO_OPENAI_MODEL` affects unfinished `openai` runs as well
as new ones. Verify the configured model and API protocol before resuming a
build after a provider configuration change.

## Refinement requests

`app/config/refinement_policy.yaml` owns named `llm_profiles`. The shipped
`classifier`, `impact_analyzer`, `architecture`, and `codegen` profiles use
`api_type: google` and `model: gemini-3.8-flash`. Refinements started in Studio
use the selected Studio model instead of a profile's provider and model, so
change those with the [Studio model](#studio-models) variables; the profiles
apply as written only when no Studio model is selected. Onboarding keeps the
top-level settings of an existing workspace policy but rewrites the file
without comments, and replaces a file that is not valid YAML with the shipped
defaults.

An explicit provider/model profile owns its request settings. Set a native
output limit such as `max_output_tokens` in that profile when needed; the
workflow environment's `LLM_MAX_TOKENS` is not inherited by a complete profile.

Classification, impact planning, and structured patch generation use these
profiles. The `architecture` profile is advisory workflow context; the workflow
runner still selects its model through the workflow runtime configuration.
ACP coding adapters run a separate coding agent with separate configuration;
the shipped ACP provider remains disabled. Choosing a model does not install or
enable Codex or Claude Code.
