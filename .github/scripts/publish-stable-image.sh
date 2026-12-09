#!/usr/bin/env bash
set -euo pipefail

local_image=$1
stable_ref=$2
if [[ ! $stable_ref =~ ^ghcr\.io/([a-z0-9._-]+/[a-z0-9._-]+):stable$ ]]; then
	echo 'Expected a GHCR image with the :stable tag' >&2
	exit 1
fi
image=ghcr.io/${BASH_REMATCH[1]}

push_log=$(mktemp)
trap 'rm -f "$push_log"' EXIT
docker tag "$local_image" "$stable_ref"
docker push "$stable_ref" | tee "$push_log"
digest=$(awk '$1 == "stable:" && $2 == "digest:" {print $3}' "$push_log")
if [[ ! $digest =~ ^sha256:[a-f0-9]{64}$ ]]; then
	echo 'Could not identify the pushed image digest' >&2
	exit 1
fi
if [[ $(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$stable_ref") != "$digest" ]]; then
	echo ':stable does not resolve to the pushed digest' >&2
	exit 1
fi
printf 'Published :stable at:\n\n    %s@%s\n' "$image" "$digest" >>"$GITHUB_STEP_SUMMARY"
