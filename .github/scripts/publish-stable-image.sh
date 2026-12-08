#!/usr/bin/env bash
set -euo pipefail

local_image=$1
version_ref=$2
if [[ ! $version_ref =~ ^ghcr\.io/([a-z0-9._/-]+):([0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
	echo "Expected a full GHCR version reference" >&2
	exit 1
fi
repository=${BASH_REMATCH[1]}
version=${BASH_REMATCH[2]}
image=ghcr.io/$repository

# A failed lookup is not evidence that the version tag is free.
token=$(curl -fsS --get https://ghcr.io/token \
	--data-urlencode service=ghcr.io --data-urlencode "scope=repository:$repository:pull" | jq -er '.token | select(length > 0)')
status=$(curl -sS --head --output /dev/null --write-out '%{http_code}' \
	--header "Authorization: Bearer $token" \
	--header 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.docker.distribution.manifest.list.v2+json' \
	"https://ghcr.io/v2/$repository/manifests/$version")
case $status in
404) ;;
200)
	echo "Refusing to overwrite immutable version $version_ref" >&2
	exit 1
	;;
*)
	echo "Could not establish that $version_ref is unused (HTTP $status)" >&2
	exit 1
	;;
esac

digest_of() { docker buildx imagetools inspect "$1" --format '{{.Manifest.Digest}}'; }
docker tag "$local_image" "$version_ref"
docker push "$version_ref"
digest=$(digest_of "$version_ref")
[[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
docker buildx imagetools create --prefer-index=false --tag "$image:stable" "$image@$digest"
[[ $(digest_of "$image:stable") == "$digest" ]]
printf 'Published %s and advanced :stable to:\n\n    %s@%s\n' "$version_ref" "$image" "$digest" >>"$GITHUB_STEP_SUMMARY"
