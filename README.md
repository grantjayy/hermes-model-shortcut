# hermes-model-shortcut

`!m <alias> <prompt>` starts a Discord or Slack thread on a model you choose. An alias is a name for a model in Hermes `model_aliases`. The plugin runs the rest of the message as a normal prompt.

## Why

- Pick a model in the first message without running `/model` first.
- Keep the choice local to that thread. Other threads and the default model stay unchanged.
- See the selected model and reasoning effort in a separate notice.
- The thread keeps its model after a gateway restart.

## Requirements

- Hermes Agent with the `pre_gateway_dispatch` and `on_session_start` hooks. The tests run on [Hermes Agent Oren](https://github.com/grantjayy/hermes-agent-oren) (the reference names the revision). Upstream Hermes Agent main has every gateway interface that the plugin calls, but the tests do not run on it.
- A Discord or Slack gateway. The sender must be allowed to run `/model`. Discord must create a thread for the message.
- A configured credential for the alias provider. The plugin adds no credential or service of its own.

## Install

1. Clone `https://github.com/grantjayy/hermes-model-shortcut.git` into `plugins/hermes-model-shortcut` in the Hermes profile directory.
2. In that profile, run `hermes plugins enable hermes-model-shortcut`.
3. Add an alias in the profile configuration, then restart its gateway to load the plugin.

## Configuration

The plugin has no settings of its own. Hermes enables no entry for this plugin and requires no model aliases by default:

```yaml
plugins:
  enabled: []
model_aliases: {}
```

- `plugins.enabled`: Hermes enables this plugin when the list includes `hermes-model-shortcut`.
- `model_aliases`: Add a lowercase alias under this map and set its `model` and provider as for `/model`.
- `model_aliases.<alias>.reasoning_effort`: Optional. If unset, the turn uses the configured effort.

For example, add the alias `focus` with `model: claude-sonnet-4-6`, `provider: anthropic` and `reasoning_effort: high`.

## How it works

Start with `!m focus Explain this code`. On Discord, send it in a channel where Hermes creates threads. On Slack, send it as a top-level channel or direct message. Use `/model` instead in an existing thread.

The plugin posts a notice such as `Router: sonnet-4.6:high (!m)`. It omits unset effort and shows `:none` when reasoning is off. The prompt runs without waiting for the notice.

Hermes saves the model and provider across restarts without saving credentials or endpoints. Saved effort returns on the next ordinary message. An automatic resume uses configured effort until then. A later `/model` or `/reasoning` takes precedence over the saved effort.

## Tests

With the isolated test environment prepared [as described in the reference](docs/reference.md#test-recipe), run this from the Hermes host checkout:

```bash
env -i HOME="$WORK/userhome" PATH=/usr/bin:/bin:/usr/sbin:/sbin HERMES_HOME="$WORK/home" \
  HERMES_RUNTIME_DIR="$WORK/home/tools" TMPDIR="$WORK/tmp" \
  HERMES_PYTHON="$WORK/test-venv/bin/python" /bin/bash scripts/run_tests.sh \
  "$PLUGIN/tests/test_model_shortcut.py" -j 1 --file-retries 0 --file-timeout 900 \
  --scratch-directory "$WORK/tmp" -- -p no:cacheprovider \
  --junitxml="$WORK/evidence/test_model_shortcut.xml"
```

## License

[MIT](LICENSE).
