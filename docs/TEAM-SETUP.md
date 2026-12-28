# Team setup

secondmate is a maker-checker plugin: your agent writes code, a different model reviews it. This page gets you running.

For colleagues working in independent clones, also follow [the opt-in team workflow](team-workflow.md).
The repository owner must deploy candidate CI and configure the required MERGE queue first;
installing this plugin alone does not enable shared integration enforcement.

## Install or update

Install (from README.md quick start):

```sh
claude plugin marketplace add eshwarvijay/secondmate
claude plugin install secondmate@secondmate
```

Update: `claude plugin marketplace update secondmate`, then `claude plugin update secondmate@secondmate`, then restart Claude Code.

## One-time models config (required)

The launcher refuses to run without your own config. Profile ARNs are specific to your AWS account and region; the owner's ARNs will not work for you.

1. `mkdir -p ~/.config/secondmate`
2. Copy the plugin's `bin/models.example.json` to `~/.config/secondmate/models.json`.
3. In each `"profile"`, replace every `REPLACE`, `REGION`, and `ACCOUNT_ID` placeholder with your inference-profile ARN, shaped
   `arn:aws:bedrock:<region>:<your-account-id>:application-inference-profile/<profile-id>`.
4. If you have AWS CLI access, you can list your profiles with `aws bedrock list-inference-profiles --region <region>`.

## Check it

`bin/models.py resolve --tier critical --role checker` should print one ARN and exit 0. A refusal names the problem.

## What changes for you

1. The launcher refuses without that config; there is no silent default.
2. Pick a tier with `--tier critical|normal|light` (default `normal`) on `launch-checker.sh` and `models.py`.
3. Ponytail rounds: loop rounds 1-2 are full, round 3 and later ultra; shown by `bin/models.py ponytail-level --round N`.
4. A checker in the same model family as the maker is refused (R1).
5. A critical run needs a frontier checker (R2).
6. Passing `--model` or `--provider` after `--` to `launch-checker.sh` is refused unless you pass `--allow-model-override --reason TEXT`, which is logged.
7. Legacy hold delta-equivalence is OFF unless you set `SM_HOLD_DELTA_EQUIVALENCE=1`. Team mode ignores that flag and keeps human approval bound to the exact reviewed SHA.

## Optional: Shared per-repo team memory (`SM_FUNES_MEMORY=1`)

Existing Secondmate setups running on legacy `decisions.jsonl` and `audit/` files are **100% undisrupted** unless you opt in by setting `SM_FUNES_MEMORY=1`.

1. Enable the flag, let doctor install the SHA-256-pinned `eshwarvijay/funes` (GCS-enabled fork) + `trufflehog` binaries, and wire your coding agents (`claude`, `pi`, `agy`):
   ```sh
   export SM_FUNES_MEMORY=1
   bin/doctor.sh --heal    # installs funes + trufflehog and runs `funes add <agent>` for installed CLIs
   ```
   *(Ensure `~/.local/bin` is on your `PATH`. Always launch `agy`, `claude`, and `pi` from inside a git repository rather than a multi-repo parent folder so sessions carry `repo` attribution for `--current-repo` syncs.)*
2. Authenticate to Google Cloud once:
   ```sh
   gcloud auth application-default login
   ```
   Ensure your account has `roles/storage.objectUser` on your repo's GCS bucket/prefix (with Object Versioning + Soft Delete enabled).
3. Declare the shared remote once in that target repository's own `.funes.toml` (keeping `funes` and `secondmate` 100% generic/public) and trust it locally:
   ```sh
   # Repo owner (once per repo — then commit .funes.toml to that repo):
   bin/init-repo-funes.sh --repo . --remote gs://<your-team-bucket>/<repo-name> --trust

   # Every teammate after cloning (2 commands: doctor heal above + trust the repo's .funes.toml):
   funes config trust-repo   # or: bin/init-repo-funes.sh --repo . --trust-existing --expected-remote gs://<your-team-bucket>/<repo-name>
   ```
   *(If you run `/secondmate-doctor` with `SM_FUNES_MEMORY=1` inside a repo without `.funes.toml`, doctor prompts you for the repo's remote URI and creates + trusts `.funes.toml` for you — or pass `SM_FUNES_REMOTE=gs://<your-team-bucket>/<repo-name>`.)*
4. Convert versioned `audit/` records, drain preserved worktree traces + `claude`/`pi`/`agy` spools, push only the current repo's traces to GCS, and inspect the Sync & Attribution Receipt (run after Step 11 audit commit or batch close; `close-out.sh` automatically preserves ephemeral worktree traces before removing a merged worktree):
   ```sh
   SM_FUNES_MEMORY=1 bin/sync-memory.sh --yes
   ```
5. Query both raw colleague transcripts and curated Secondmate `audit/` records for the current repo:
   ```sh
   funes recall "why did we build this converter" --current-repo
   ```

## Where to ask

Open an issue on the repo.
