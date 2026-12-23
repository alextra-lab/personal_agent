#!/bin/bash
# Write git bundles of an untrusted workspace (ADR-0159 D8.8, Amendment 1 A2; FRE-1682, FRE-1685,
# FRE-1822).
#
#   handoff-bundle <branch>          reads /workspace (read-only), writes /out/job.bundle:
#                                    the agent's last commit on <branch>
#   handoff-bundle --save <branch>   writes /out/save.bundle: a save commit on top of that commit,
#                                    with the files that the agent did not commit
#
# The two modes run in two containers. The gateway copies job.bundle out before the save mode
# starts, so a save that fails or runs out of time never costs the agent's commits.
#
# The workspace is untrusted: the agent controlled all of /workspace/.git and every file. So git
# never opens it as a repository, and never reads its config, hooks, attributes or refs through git:
#
#   1. The script reads the branch head from the loose ref file or packed-refs, as text. It accepts
#      40 hex characters only.
#   2. git runs in a new bare repo in /tmp. The workspace gives only its object store (the main
#      store in bundle mode, an alternate in save mode). The script writes the one ref there
#      itself, from its own argument.
#   3. Every setting that can run a program is also set on the command line (a second layer).
#   4. The save mode never runs git add, status or ls-files on the workspace. It lists files with
#      find, leaves out the paths of the lists below by name (so a "!" line in the agent's
#      .gitignore cannot put a folder back), hashes with --no-filters (so .gitattributes changes no
#      byte), and builds the tree with update-index --index-info. New objects and the index go to
#      /out. The script makes no copy of the workspace.
#
# The container has no network and no secrets. That is the other boundary. The gateway checks each
# bundle again in its own mirror (fsck, parent, ancestry, the tree).
#
# Exit status of the save mode: 0 a save commit and /out/save.bundle; 10 nothing to save; 12 too
# large (total size or file count); 3 any other failure.
set -eu
set -o pipefail

# The paths below are the container's. The tests move them with HANDOFF_* variables. The container
# sets none of them (container_profiles.yaml lists its whole environment).
WORKSPACE="${HANDOFF_WORKSPACE:-/workspace}"
OUT="${HANDOFF_OUT:-/out}"
clean="${HANDOFF_CLEAN:-/tmp/handoff.git}"

# Kept in step with personal_agent.dev_agent.save_policy. A test fails if they differ.
EXCLUDE_ANY_DEPTH="node_modules .venv __pycache__ .cache .npm .uv-cache .pytest_cache .mypy_cache .ruff_cache"
EXCLUDE_ROOT="build out coverage .next .nuxt .svelte-kit .turbo target"
MAX_FILE_BYTES=52428800
MAX_TOTAL_BYTES=67108864
MAX_FILES=20000
# A fixed identity and fixed dates: the same work gives the same commit id.
SAVE_NAME="Seshat dev agent"
SAVE_EMAIL="dev-agent@seshat.invalid"
SAVE_DATE="946684800 +0000"
SAVE_MESSAGE="Save the agent's uncommitted work"

mode=bundle
if [ "${1:-}" = "--save" ]; then
  mode=save
  shift
fi
branch="${1:-}"
case "$branch" in
  ''|-*|*..*|*[!A-Za-z0-9._/-]*)
    echo "handoff-bundle: bad branch name" >&2
    exit 2
    ;;
esac

fail() {
  echo "handoff-bundle: $1" >&2
  exit 3
}

ws="$WORKSPACE/.git"
ref="refs/heads/${branch}"
[ -d "$ws" ] && [ ! -L "$ws" ] || fail "the workspace has no .git folder"
[ -d "$ws/objects" ] || fail "the workspace has no object store"

head=""
if [ -f "$ws/$ref" ] && [ ! -L "$ws/$ref" ]; then
  head=$(sed -n '1p' "$ws/$ref")
elif [ -f "$ws/packed-refs" ] && [ ! -L "$ws/packed-refs" ]; then
  head=$(awk -v r="$ref" '$2 == r { print $1; exit }' "$ws/packed-refs")
fi
case "$head" in
  *[!0-9a-f]*|'') fail "the branch head is not a commit id" ;;
esac
[ "${#head}" -eq 40 ] || fail "the branch head is not a commit id"

git_safe() {
  GIT_DIR="$clean" git \
    -c safe.directory='*' \
    -c core.hooksPath=/dev/null \
    -c core.fsmonitor=false \
    -c core.sshCommand=/bin/false \
    -c core.pager=cat \
    -c core.alternateRefsCommand= \
    -c core.commitGraph=false \
    -c core.multiPackIndex=false \
    -c protocol.allow=never \
    -c gc.auto=0 \
    "$@"
}

git -c init.templateDir= init -q --bare --template= "$clean"

if [ "$mode" = save ]; then
  # New objects and the index go to the output folder. The workspace objects are read-only here.
  mkdir -p "$OUT/objects"
  export GIT_OBJECT_DIRECTORY="$OUT/objects"
  export GIT_ALTERNATE_OBJECT_DIRECTORIES="$ws/objects"
  export GIT_INDEX_FILE="$OUT/save.index"
else
  export GIT_OBJECT_DIRECTORY="$ws/objects"
fi

git_safe update-ref "$ref" "$head"

if [ "$mode" = bundle ]; then
  git_safe bundle create "$OUT/job.bundle" "$ref"
  git_safe bundle verify -q "$OUT/job.bundle"
  exit 0
fi

# ---- save mode ---------------------------------------------------------------------------------

# 1. List the files. One find, which prunes by name. Each entry is "f <permission bits> <size>
# <path>" for a regular file (a link is not one), or "g 0 0 <path>" for a .git entry.
excluded=()
for name in $EXCLUDE_ANY_DEPTH; do excluded+=(-o -name "$name"); done
for name in $EXCLUDE_ROOT; do excluded+=(-o -path "$WORKSPACE/$name"); done
listing="$OUT/save.list"
find -P "$WORKSPACE" -xdev -mindepth 1 \
  \( -type d \( -false "${excluded[@]}" \) -prune \) -o \
  \( -name .git -printf 'g 0 0 %P\0' -prune \) -o \
  \( -type f -printf 'f %m %s %P\0' \) > "$listing" || fail "the file list failed"

entries=()
# A nested repo is a folder with its own .git entry. Its files are not the agent's job result.
declare -A nested=()
while IFS= read -r -d '' entry; do
  if [ "${entry%% *}" = g ]; then
    dotgit="${entry#g 0 0 }"
    case "$dotgit" in */.git) nested["${dotgit%/.git}"]=1 ;; esac
  else
    entries+=("${entry#f }")
  fi
done < "$listing"

keep_paths=()
keep_modes=()
total=0
for entry in "${entries[@]}"; do
  perm="${entry%% *}"
  rest="${entry#* }"
  size="${rest%% *}"
  path="${rest#* }"
  case "$path" in
    *$'\n'*|*$'\r') continue ;;
    .git|*/.git) continue ;;
  esac
  [ "$size" -le "$MAX_FILE_BYTES" ] || continue
  dir="$path"
  skip=""
  while [[ "$dir" == */* ]]; do
    dir="${dir%/*}"
    if [ -n "${nested[$dir]:-}" ]; then skip=1; break; fi
  done
  [ -z "$skip" ] || continue
  keep_paths+=("$path")
  if [ $(( 8#$perm & 8#100 )) -ne 0 ]; then keep_modes+=(100755); else keep_modes+=(100644); fi
  total=$(( total + size ))
  # Stop before any hash: the sum is known from the sizes alone.
  if [ "$total" -gt "$MAX_TOTAL_BYTES" ] || [ "${#keep_paths[@]}" -gt "$MAX_FILES" ]; then
    echo "handoff-bundle: the files to save are over the limit" >&2
    exit 12
  fi
done

# 2. Start from the last commit, then lay the files over it.
git_safe read-tree "$head"

if [ "${#keep_paths[@]}" -gt 0 ]; then
  # Each line is "./<path>". Git reads a line that starts with a double quote as a C-quoted path,
  # so a name such as "x".md would open another file. No line starts with a quote here.
  list="$OUT/save.paths"
  : > "$list"
  for path in "${keep_paths[@]}"; do printf './%s\n' "$path" >> "$list"; done
  mapfile -t ids < <(cd "$WORKSPACE" && git_safe hash-object -w --no-filters --stdin-paths < "$list") \
    || fail "hashing failed"
  [ "${#ids[@]}" -eq "${#keep_paths[@]}" ] || fail "hashing gave a wrong count"
  info="$OUT/save.info"
  : > "$info"
  for i in "${!keep_paths[@]}"; do
    printf '%s %s\t%s\0' "${keep_modes[$i]}" "${ids[$i]}" "${keep_paths[$i]}" >> "$info"
  done
  # Git skips a path that it refuses (.GIT/x, git~1/x): update-index prints "Ignoring path".
  git_safe update-index -z --index-info < "$info" || fail "the index update failed"
fi

# 3. A file of the last commit that is gone from the workspace is a deletion. A link or a
# submodule of the last commit stays, so the gateway still refuses a committed link.
zero=0000000000000000000000000000000000000000
while IFS= read -r -d '' item; do
  meta="${item%%$'\t'*}"
  path="${item#*$'\t'}"
  set -- $meta
  [ "$1" != 120000 ] && [ "$1" != 160000 ] || continue
  if [ ! -e "$WORKSPACE/$path" ] && [ ! -L "$WORKSPACE/$path" ]; then
    printf '0 %s\t%s\0' "$zero" "$path"
  fi
done < <(git_safe ls-tree -r -z "$head") | git_safe update-index -z --index-info

# 4. The save commit, only if the tree differs from the last commit's tree.
tree=$(git_safe write-tree)
[ "$tree" != "$(git_safe rev-parse "$head^{tree}")" ] || exit 10

commit=$(
  GIT_AUTHOR_NAME="$SAVE_NAME" GIT_AUTHOR_EMAIL="$SAVE_EMAIL" GIT_AUTHOR_DATE="$SAVE_DATE" \
  GIT_COMMITTER_NAME="$SAVE_NAME" GIT_COMMITTER_EMAIL="$SAVE_EMAIL" GIT_COMMITTER_DATE="$SAVE_DATE" \
    git_safe commit-tree "$tree" -p "$head" -m "$SAVE_MESSAGE"
)
git_safe update-ref "$ref" "$commit"
git_safe bundle create "$OUT/save.bundle" "$ref"
git_safe bundle verify -q "$OUT/save.bundle"
