#!/bin/sh
# How machines boot, and how to put it back.
#
#     deploy/aws/boot-mode.sh              what it is now
#     deploy/aws/boot-mode.sh split        a small core image at boot, the rest on demand
#     deploy/aws/boot-mode.sh classic      the one image with everything in it, as before
#     deploy/aws/boot-mode.sh power on     the root helper ends idle machines
#     deploy/aws/boot-mode.sh power off    only sudo, as before
#
# A parameter each, read by a machine as it boots. Nothing is built, nothing is
# deployed, and no machine that is already up changes: the next one does. So
# going back is one command and takes effect on the next Start.
#
# `classic` always works. It is the image that was pinned before any of this, in
# its own repository, and nothing here builds over it or prunes it.

set -eu

STACK=${STACK:-proteincad}
REGION=${REGION:-${AWS_DEFAULT_REGION:-us-east-1}}

out() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
get() {
  aws ssm get-parameter --region "$REGION" --name "$1" --query Parameter.Value --output text
}
put() {
  aws ssm put-parameter --region "$REGION" --name "$1" --type String --overwrite \
    --value "$2" >/dev/null
}

MODE=$(out BootModeParameter)
[ -n "$MODE" ] && [ "$MODE" != "None" ] || {
  echo "stack $STACK has no boot switch yet: cd deploy/aws/cdk && npx aws-cdk deploy"; exit 1
}
CORE=$(out CoreImageParameter)
POWER=$(out PowerHelperParameter)

case "${1:-}" in
  "") ;;
  classic) put "$MODE" classic ;;
  split)
    case "$(get "$CORE")" in
      ""|*REPLACE*)
        echo "no core image is pinned, so split would fall back to classic at every boot."
        echo "Build it first:  deploy/aws/worker/build.sh core"; exit 1 ;;
    esac
    put "$MODE" split ;;
  power)
    case "${2:-}" in
      on|off) put "$POWER" "$2" ;;
      *) echo "usage: $0 power on|off"; exit 1 ;;
    esac ;;
  *) echo "usage: $0 [classic|split|power on|power off]"; exit 1 ;;
esac

printf 'boot mode     %s\n' "$(get "$MODE")"
printf 'power helper  %s\n' "$(get "$POWER")"
printf 'classic image %s\n' "$(get "$(out ImageParameter)")"
printf 'core image    %s\n' "$(get "$CORE")"
[ -z "${1:-}" ] || echo "The next machine to start uses this. One that is already up does not change."
