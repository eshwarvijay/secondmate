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

## Where to ask

Open an issue on the repo.
