#!/bin/sh
# Build the model image, or fetch the weights. Both happen inside AWS.
#
#     deploy/aws/worker/build.sh image      about 35 minutes
#     WITHOUT=placer deploy/aws/worker/build.sh image    ship the other three
#     deploy/aws/worker/build.sh core       the small image; see ../boot-mode.sh
#     deploy/aws/worker/build.sh weights    about 40 minutes
#     deploy/aws/worker/build.sh weights esmfold     just that one
#     deploy/aws/worker/build.sh weights esm3        the second engine, 5.5 GB
#     deploy/aws/worker/build.sh weights proteina    the third, 7.0 GB
#     deploy/aws/worker/build.sh weights rfdiffusion_aa  the all-atom one, 1.3 GB
#     deploy/aws/worker/build.sh weights rfdiffusion3    the broadest one, 2.7 GB
#     deploy/aws/worker/build.sh weights boltz1          the predictor, 3.9 GB
#     deploy/aws/worker/build.sh weights boltz2          the same program's newer
#                                                        checkpoint, 6.2 GB: structure
#                                                        plus the affinity head plus a
#                                                        1.9 GB dictionary archive. No
#                                                        image rebuild -- `boltz==2.2.1`
#                                                        in the core image is Boltz-2's
#                                                        own code and already runs both.
#                                                        The machine unpacks the archive
#                                                        to another 1.9 GB of its disk.
#     deploy/aws/worker/build.sh weights rpxdock_ilv_h   docking's tables, 0.4 GB
#     deploy/aws/worker/build.sh weights ligandmpnn      the sequence designer that sees ligands, 42 MB
#     deploy/aws/worker/build.sh weights dynamicmpnn     the multi-state sequence designer, 180 MB.
#                                                        Publishes files NO IMAGE HERE CAN LOAD:
#                                                        it needs an environment of its own that
#                                                        neither Dockerfile builds. See
#                                                        docs/dynamicmpnn.md, "Going hosted".
#
# `weights` with no model named fetches what every deployment needs and leaves
# out the engines a deployment may not be using -- so ask for those by name.
# ESM3 is 5.5 GB and Proteina-Complexa's protein-target pair is 7.0 GB, neither
# of which is any use to a deployment running only RFdiffusion.
#
# Proteina's other two protocols are separate again, and most deployments do not
# want them: `proteina_ligand` is 5.9 GB and only the small-molecule protocol
# loads it, `proteina_ame` the same for active-site scaffolding. All six files
# together are 19 GB. None of them needs an account -- NVIDIA serve them
# anonymously from NGC.
#
# If the hub ever rate-limits the anonymous download, a token helps: put one in
# Secrets Manager and name it at deploy time, which is optional and off by
# default:
#
#     cdk deploy -c proteincad:hfTokenSecret=proteincad/hf-token
#
# Neither needs Docker on this machine, and neither uploads anything from it.
# The image is built for linux/amd64 and pushed straight to ECR; the weights
# are fetched from their official sources straight into the bucket. The only
# thing that leaves here is a `start-build` call.
#
# That matters twice over. Building the image on an Apple Silicon laptop
# produces an arm64 image, which a g4dn cannot run at all -- and the weights
# are twelve and a half gigabytes each way, which over a domestic connection is
# most of an evening.
#
# Both projects read the build context `cdk deploy` uploaded, so what they
# build is the version you deployed. If you have changed the Dockerfile or the
# publisher since, `cdk deploy` again first.

set -eu

# The checkout, from this script's own location, so it can be run from
# anywhere -- the context comparison below has to read the real files.
HERE=$(cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(cd -- "$HERE/../../.." && pwd)

WHAT=${1:-}
ONLY=${2:-}
STACK=${STACK:-proteincad}
REGION=${REGION:-${AWS_DEFAULT_REGION:-us-east-1}}

case "$WHAT" in
  image)   KEY=ImageBuildProject; DOCKERFILE=Dockerfile; PARAMETER=ImageParameter ;;
  core)    KEY=CoreBuildProject; DOCKERFILE=Dockerfile.core; PARAMETER=CoreImageParameter ;;
  weights) KEY=WeightsBuildProject ;;
  *) echo "usage: $0 image|core|weights [model]"; exit 1 ;;
esac

project=$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$KEY'].OutputValue" --output text)
[ -n "$project" ] && [ "$project" != "None" ] || {
  echo "no $KEY output on stack $STACK in $REGION -- has it been deployed?"; exit 1
}

# --- is the source CodeBuild would read the source on this disk? -----------
#
# `start-build` builds the context `cdk deploy` uploaded, not the files here,
# and nothing anywhere said so at the moment it mattered. The way that goes
# wrong: fix something, `cdk deploy`, build, the build fails for an unrelated
# reason, fix *that*, run build.sh again -- and the second build silently
# compiles the first upload, because the second fix was never uploaded. The
# only clue is a log line that still says what the old code said, which you
# have to already suspect to go looking for.
#
# Cheap to rule out, because the image is made of a handful of files: this
# Dockerfile and the ones it COPYs. They are compared against the copies inside
# the uploaded zip -- 15 MB and a few seconds, against thirty-five minutes of
# paid build on source nobody is running. The RFdiffusion patch is in the list
# for the same reason as the rest, and a sharper one: a stale patch either
# fails `git apply --check` and stops the build, or applies and ships
# potentials that are not the ones in this checkout.
#
# FORCE=1 skips it, for the real case where you do want the deployed version
# rebuilt as it is -- repinning after an image was deleted from ECR, say.
if [ "$WHAT" != "weights" ] && [ "${FORCE:-}" != "1" ] && command -v unzip >/dev/null; then
  where=$(aws codebuild batch-get-projects --region "$REGION" --names "$project" \
    --query 'projects[0].source.location' --output text 2>/dev/null || echo "")
  case "$where" in
    */*)
      tmp=$(mktemp -d)
      trap 'rm -rf "$tmp"' EXIT
      if aws s3 cp --region "$REGION" "s3://$where" "$tmp/context.zip" --quiet 2>/dev/null; then
        stale=""
        for file in "deploy/aws/worker/$DOCKERFILE" \
                    deploy/aws/worker/model_runner.py \
                    deploy/aws/worker/patches/rfdiffusion-group-potentials.patch \
                    proteincad/colab_worker.py; do
          unzip -p "$tmp/context.zip" "$file" > "$tmp/theirs" 2>/dev/null || {
            stale="$stale
  $file -- not in the uploaded context at all"
            continue
          }
          if ! cmp -s "$tmp/theirs" "$ROOT/$file"; then
            stale="$stale
  $file"
          fi
        done
        if [ -n "$stale" ]; then
          cat <<MESSAGE

The source CodeBuild would build is not the source in this checkout:
$stale

So this build would compile the last upload, not your changes, and take
thirty-five minutes to do it. Upload them first -- that is what puts the
build context in the bucket:

  (cd $ROOT/deploy/aws/cdk && npx aws-cdk deploy)

then run this again. If you meant to rebuild the deployed version as it
stands, FORCE=1 $0 $WHAT.
MESSAGE
          exit 1
        fi
        echo "the uploaded context matches this checkout"
      fi
      rm -rf "$tmp"
      trap - EXIT

      # Three seconds against thirty-five minutes. `e3nn==0.5.4` sat in two
      # dependency tuples for weeks and PyPI has never published it; because
      # pip is all-or-nothing it took five good packages down with it, and the
      # build reported the symptom (`No module named 'openbabel'`) from a gate
      # two steps later. Two builds were spent on that. This asks the index
      # about every pin in colab_worker.py before spending the time.
      #
      # Only a definite answer stops the build: an index that cannot be reached
      # prints `??` and the check still exits 0, because being offline is not
      # evidence of a bad pin. PIN_CHECK=0 skips it.
      if [ "${PIN_CHECK:-1}" = "1" ] && [ -f "$ROOT/tools/check_pins.py" ]; then
        if ! python3 "$ROOT/tools/check_pins.py"; then
          cat <<'MESSAGE'

A pinned dependency does not exist at the index, so this build would fail --
and not where you would expect it to, because pip installs a group or none of
it. Fix the pin above, `cdk deploy` to upload it, then run this again.
PIN_CHECK=0 to build anyway.
MESSAGE
          exit 1
        fi
      fi ;;
  esac
fi

set -- --region "$REGION" --project-name "$project"

# Ship the image without one model, for this build only.
#
#     WITHOUT=placer deploy/aws/worker/build.sh image
#
# The Dockerfile asserts on each engine's environment and fails the build if it
# is incomplete, which is right -- an image that imports cleanly and refuses
# every job is worse. But the failure is fatal to the whole image, so one
# model's dependency going missing upstream stops the other three shipping.
# That has happened: DGL stopped serving any wheel for the torch PLACER pins,
# and a Proteina fix sat undeployed behind it.
#
# No redeploy: these are CodeBuild variables with a default of 1, overridden
# per build. The image is still pinned in SSM afterwards, so remember that what
# is now live is missing a model until the next full build.
if [ -n "${WITHOUT:-}" ]; then
  [ "$WHAT" = "image" ] || { echo "WITHOUT only applies to: $0 image"; exit 1; }
  case "$WITHOUT" in
    placer)   off=WITH_PLACER ;;
    proteina) off=WITH_PROTEINA ;;
    rfaa)     off=WITH_RFAA ;;
    rfd3)     off=WITH_RFD3 ;;
    rpxdock)  off=WITH_RPXDOCK ;;
    *) echo "WITHOUT=$WITHOUT is not a model this can leave out: placer, proteina, rfaa, rfd3, rpxdock"
       exit 1 ;;
  esac
  set -- "$@" --environment-variables-override "name=$off,value=0,type=PLAINTEXT"
  echo "building WITHOUT $WITHOUT -- the image will refuse those jobs"
fi

if [ -n "$ONLY" ]; then
  [ "$WHAT" = "weights" ] || { echo "a model name only applies to: $0 weights"; exit 1; }
  set -- "$@" --environment-variables-override "name=ONLY,value=$ONLY,type=PLAINTEXT"
  echo "fetching only: $ONLY"
fi

id=$(aws codebuild start-build "$@" --query 'build.id' --output text)
echo "started $id"
echo "  logs: aws logs tail /aws/codebuild/$project --follow"
echo

# Poll rather than `codebuild wait`, which does not exist. A minute between
# looks: these take tens of minutes and a tighter loop only costs API calls.
while :; do
  status=$(aws codebuild batch-get-builds --region "$REGION" --ids "$id" \
    --query 'builds[0].buildStatus' --output text)
  phase=$(aws codebuild batch-get-builds --region "$REGION" --ids "$id" \
    --query 'builds[0].currentPhase' --output text)
  case "$status" in
    IN_PROGRESS) printf '  %s  %s\n' "$(date -u +%H:%M:%S)" "$phase"; sleep 60 ;;
    SUCCEEDED)   break ;;
    *) printf '\n%s: %s in phase %s\n' "$project" "$status" "$phase"
       echo "  aws logs tail /aws/codebuild/$project --since 2h"
       exit 1 ;;
  esac
done

printf '\n%s succeeded.\n\n' "$project"
if [ "$WHAT" != "weights" ]; then
  param=$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$PARAMETER'].OutputValue" --output text)
  pinned=$(aws ssm get-parameter --region "$REGION" --name "$param" \
    --query Parameter.Value --output text)
  cat <<EOF
Every GPU machine created from now on pulls:

  $pinned

There is nothing to restart. A machine running right now keeps the image it
booted with; the next one picks this up.
EOF
  if [ "$WHAT" = "core" ]; then
    echo
    echo "That is the core image, used only while the boot mode is split:"
    echo "  deploy/aws/boot-mode.sh split      (and classic to go back)"
  fi
else
  bucket=$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='Bucket'].OutputValue" --output text)
  aws s3 ls --region "$REGION" --summarize --human-readable --recursive \
    "s3://$bucket/weights/" | tail -3
fi
