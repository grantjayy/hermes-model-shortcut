# Model shortcut reference

## Gateway contract

The tests use Hermes Agent Oren revision `b4035a9d9363c0bce51d123ded8b8aa6bb75ce4f` with Python 3.14. The plugin needs the `pre_gateway_dispatch` and `on_session_start` hooks. It also needs the gateway's authorization, thread delivery, session state, and model rehydration interfaces. The module docstring lists the gateway methods it calls.

Only messages that create new threads qualify. A Discord message must create an automatic thread. A top-level Slack message acts as its own thread root. The session store must not already have a row for the thread. The gateway handles messages in busy threads before this plugin sees them.

The shortcut honors the gateway's sender authorization and `/model` permissions. It rejects unknown aliases, unavailable providers, missing prompts, and prompts that start with `/`. Aliases with their own `base_url`, `api_key`, or `key_env` require `/model` instead.

The native model switch resolves the full route. The alias route excludes channel and default provider overrides. The gateway creates the session row, then the plugin saves the model and provider through the native session store. On restart, Hermes resolves the endpoint and credential together from the provider. This prevents pairing one endpoint with another endpoint's credential.

The plugin saves the alias and its optional effort as session metadata. It can still read saved effort from the metadata key that uses the plugin's earlier ID. An authorized `/model` or `/reasoning` choice removes saved effort so it cannot return on a later turn. This includes picker commands and quick commands that point to those commands.

## Test recipe

Use a source checkout of the Hermes revision above and a local Hermes tools store with Python 3.14 and uv. Run the recipe from Bash. Set these paths before running it:

- `HOST`: absolute path to the Hermes checkout.
- `PLUGIN`: absolute path to this plugin checkout.
- `WORK`: absolute path to a new test directory outside the live Hermes profile.
- `TOOLS`: absolute path to the installed Hermes tools store that contains `facts.json`. The recipe reads but does not modify it.

The build copies the two tools into isolated storage so the package manager does not write to a live installation. The runtime export omits the host's development and test groups. The plugin's test requirements supply those pins. Pass the host lock to retain the host's dependency overrides.

```bash
mkdir -p "$WORK/home/tools" "$WORK/userhome" "$WORK/tmp" "$WORK/evidence" "$WORK/uv-cache"
PM_PY=$(python3 - "$TOOLS" "$WORK/home/tools" <<'PY'
import json
import pathlib
import shutil
import sys

source, target = map(pathlib.Path, sys.argv[1:])
facts = json.loads((source / "facts.json").read_text())
packages = {name: facts["packages"][name] for name in ("python", "uv")}
for record in packages.values():
    shutil.copytree(source / record["entry"], target / record["entry"], symlinks=True)
(target / "facts.json").write_text(json.dumps({"schema": facts["schema"], "packages": packages}))
print(target / packages["python"]["entry"] / "bin" / "python3")
PY
)
env -i HOME="$WORK/userhome" PATH=/usr/bin:/bin "$PM_PY" -c 'import encodings, sys; print(sys.version)'
cd "$HOST"
pm_build() {
  env -i HOME="$WORK/userhome" PATH=/usr/bin:/bin HERMES_HOME="$WORK/home" \
    HERMES_RUNTIME_DIR="$WORK/home/tools" TMPDIR="$WORK/tmp" PYTHONDONTWRITEBYTECODE=1 \
    "$PM_PY" -B -m pm.build_env "$@"
}
pm_build --source "$HOST" --export-requirements "$WORK/host-export.txt" --extra all \
  --cache "$WORK/uv-cache"
cat "$WORK/host-export.txt" "$PLUGIN/requirements.txt" "$PLUGIN/tests/requirements-test.txt" \
  > "$WORK/requirements.txt"
pm_build --requirements "$WORK/requirements.txt" --out "$WORK/test-venv" --python "$PM_PY" \
  --lock "$HOST/uv.lock" --cache "$WORK/uv-cache"
```

From `$HOST`, run the test file with the host runner. It must name `$WORK/test-venv/bin/python` as its interpreter. Run the file without retries and check the JUnit report for failures, errors, and skips.

```bash
env -i HOME="$WORK/userhome" PATH=/usr/bin:/bin:/usr/sbin:/sbin HERMES_HOME="$WORK/home" \
  HERMES_RUNTIME_DIR="$WORK/home/tools" TMPDIR="$WORK/tmp" \
  HERMES_PYTHON="$WORK/test-venv/bin/python" /bin/bash scripts/run_tests.sh \
  "$PLUGIN/tests/test_model_shortcut.py" -j 1 --file-retries 0 --file-timeout 900 \
  --scratch-directory "$WORK/tmp" -- -p no:cacheprovider \
  --junitxml="$WORK/evidence/test_model_shortcut.xml"
```

The runner uses a clean child environment. The scratch directory and the host fixtures isolate the tests. Pytest may create ignored bytecode files in the plugin checkout.
