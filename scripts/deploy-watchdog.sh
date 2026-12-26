#!/usr/bin/env bash
# Builds the Lambda bundle and applies the watchdog's OpenTofu plan.
#
# Run by .github/workflows/deploy-watchdog.yml through the org's shared
# aws.yml, which has already assumed the deploy role. The settings arrive as
# environment variables exported by name from this repository's secrets and
# variables (see the workflow). Values are never printed.
#
# An unattended deploy may add and update resources, never delete or replace
# one: a replaced Lambda, role or alarm is a gap in a watchdog for a machine
# that moves, and a deleted one may take state with it.
set -euo pipefail

: "${TF_VAR_WHISKER_SECRET_ARN:?is required}"
: "${TF_STATE_BUCKET:?is required}"

# OpenTofu reads lowercase TF_VAR_ names to match the variables in infra/.
export TF_VAR_whisker_secret_arn="$TF_VAR_WHISKER_SECRET_ARN"
# Optional. Unset leaves the alert topic in place with no subscriber.
if [ -n "${TF_VAR_ALARM_EMAIL:-}" ]; then
  export TF_VAR_alarm_email="$TF_VAR_ALARM_EMAIL"
fi
# Whether the watchdog may send commands to the device. Repository variables,
# not secrets, so whether a machine that moves may move is readable at a
# glance. CI is the last writer, so a local arm would be reverted by the next
# deploy. Must be exactly `true` or `false`; anything else fails the plan.
export TF_VAR_armed="${WATCHDOG_ARMED:-false}"
# Kept separate from WATCHDOG_ARMED on purpose, so an unverified command path
# is armed when somebody decides to, not on the next merge.
export TF_VAR_rezero_armed="${WATCHDOG_REZERO_ARMED:-false}"
export TF_VAR_recovery_grace_seconds="${WATCHDOG_RECOVERY_GRACE_SECONDS:-900}"
export TF_VAR_rearm_until="${WATCHDOG_REARM_UNTIL:-0}"
# The state bucket name embeds the AWS account id. Needed by `tofu init` and by
# the deploy role's own policy, which grants access to that bucket by ARN.
export TF_VAR_tf_state_bucket="$TF_STATE_BUCKET"
# Pins the OIDC trust policy to this repository, from context, so a rename
# cannot leave the role trusting the old path.
export TF_VAR_github_repository="$GITHUB_REPOSITORY"
export TF_VAR_github_default_branch="${GITHUB_DEFAULT_BRANCH:-main}"
lock_table="${TF_LOCK_TABLE:-lr4-watchdog-tofu-lock}"

bash scripts/package-lambda.sh

cd infra
# A backend block cannot take variables, so the bucket and lock table are
# supplied here instead of being committed. See infra/main.tf.
tofu init -input=false \
  -backend-config="bucket=${TF_VAR_tf_state_bucket}" \
  -backend-config="dynamodb_table=${lock_table}"

# The plan is saved and only that plan is applied, after the check below has
# read it. 0 means nothing to change, 2 means changes, anything else an error.
set +e
tofu plan -input=false -detailed-exitcode -out=tfplan
code=$?
set -e
case "$code" in
  0) echo "No changes to apply."; exit 0 ;;
  2) ;;
  *) exit "$code" ;;
esac

# Reads the saved plan; prints only resource addresses and actions, never
# attribute values.
tofu show -json tfplan | python3 -c '
import json, sys
plan = json.load(sys.stdin)
bad = [
    (rc["address"], "/".join(rc["change"]["actions"]))
    for rc in plan.get("resource_changes", [])
    if "delete" in rc["change"]["actions"]
]
for address, actions in bad:
    print(f"::error title=Destructive plan::{address} would be {actions}")
if bad:
    print("::error::The plan deletes or replaces resources, so it was not applied. Apply it by hand after review, or change the configuration so it only adds or updates.")
    sys.exit(1)
print("The plan deletes and replaces nothing.")
'

tofu apply -input=false tfplan
