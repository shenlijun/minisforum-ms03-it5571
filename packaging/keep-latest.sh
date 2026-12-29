#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Run only after publication. Never use a prerelease, draft or stale run as the cutoff.
set -euo pipefail
keep=${1:?expected published tag}
repo=${GITHUB_REPOSITORY:?}
api="repos/$repo"
pattern='^v[0-9]+\.[0-9]+\.[0-9]+-[0-9]+$'
[[ $keep =~ $pattern ]] || { echo "Not a stable MS-03 package tag"; exit 0; }
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"

latest=$(gh api "$api/releases/latest")
jq -e --arg keep "$keep" '.tag_name == $keep and (.draft or .prerelease | not) and .published_at' <<<"$latest" >/dev/null
id=$(jq -er '.id' <<<"$latest")
published=$(jq -er '.published_at' <<<"$latest")
[[ $(gh api "$api/commits/$keep" --jq .sha) == "${GITHUB_SHA:?}" ]]

# Check the actual public files even if the release was published manually.
deb="minisforum-ms03-it5571_${keep#v}_amd64.deb"
gh release download "$keep" --repo "$repo" -p "$deb" -p "$deb.sha256"
sha256sum "$deb" > expected
cmp expected "$deb.sha256"
[[ $(dpkg-deb -f "$deb" Package) == minisforum-ms03-it5571 ]]
[[ $(dpkg-deb -f "$deb" Version) == "${keep#v}" ]]
[[ $(dpkg-deb -f "$deb" Architecture) == amd64 ]]
cat expected

# Take both snapshots before changing the paginated lists. A partial retry may
# encounter an older version tag whose release has already been removed.
gh api --paginate "$api/releases?per_page=100" | jq -s 'add // []' > releases.json
gh api --paginate "$api/tags?per_page=100" | jq -r '.[].name' > tags
jq -e --argjson id "$id" 'any(.[]; .id == $id)' releases.json >/dev/null
grep -Fxq "$keep" tags
assert_latest() {
    [[ $(gh api "$api/releases/latest" --jq .id) == "$id" ]]
}
jq -r --arg time "$published" '.[] | select(.draft == false and .published_at < $time) | [.id, .tag_name] | @tsv' releases.json > old
while IFS=$'\t' read -r old_id tag; do
    [[ $tag =~ $pattern && $tag != "$keep" && $old_id =~ ^[0-9]+$ ]] || continue
    dpkg --compare-versions "${tag#v}" lt "${keep#v}" || continue
    assert_latest
    echo "Removing superseded release $tag"
    gh api --method DELETE "$api/releases/$old_id"
done < old

# Protect every tag still referenced by a release, including drafts.
gh api --paginate "$api/releases?per_page=100" | jq -r '.[].tag_name' > protected
grep -Fxq "$keep" protected
while IFS= read -r tag; do
    [[ $tag =~ $pattern && $tag != "$keep" ]] || continue
    dpkg --compare-versions "${tag#v}" lt "${keep#v}" || continue
    grep -Fxq "$tag" protected && continue
    assert_latest
    echo "Removing superseded tag $tag"
    gh api --method DELETE "$api/git/refs/tags/$tag"
done < tags
assert_latest
echo "Latest verified release: $keep"
