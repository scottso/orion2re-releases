#!/bin/bash
# Make a release on this Mac when GitHub has no Mac runner free: what release.yml does, with the same scripts.
#
#   tools/release_local.sh build release [X.Y.Z]   test, build, sign and notarize; publishes nothing
#   tools/release_local.sh build main              the same for the newest commit of upstream's main
#   tools/release_local.sh publish FOLDER          show what would be published
#   tools/release_local.sh publish FOLDER TAG      publish it
#
# The source is a fresh copy of the upstream commit from GitHub. The tools must be committed and pushed, because
# the release's tag points at them. Needs an Apple silicon Mac, one Developer ID Application certificate in the
# keychain and, once, notary credentials:
#   xcrun notarytool store-credentials orion2re-notary --key KEY.p8 --key-id ID --issuer ID
# Cancel a run of release.yml for the same version before publishing.
set -euo pipefail

REPO=scottso/orion2re-releases
UPSTREAM=orion2re/orion2re
APP="Orion2 Redone.app"
export NOTARY_PROFILE=${NOTARY_PROFILE:-orion2re-notary}
here=$(cd "$(dirname "$0")/.." && pwd)
cd "$here"

die() { echo "error: $*" >&2; exit 1; }
step() { echo "== $(date +%H:%M:%S) $*"; }
sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }
# field NAME: one value of NAME=value lines on standard input.
field() { sed -n "s/^$1=//p"; }

# The output goes to a log; its end is shown if the step fails.
logged() {
    local name=$1
    shift
    "$@" > "$work/logs/$name.log" 2>&1 || { tail -n 40 "$work/logs/$name.log" >&2; die "$name failed, see $work/logs/$name.log"; }
}

get_source() {
    git init -q "$src"
    git -C "$src" fetch -q --depth 1 "https://github.com/$UPSTREAM" "$upstream_sha"
    git -C "$src" checkout -q --detach FETCH_HEAD
    git -C "$src" remote add origin "https://github.com/$UPSTREAM"
    git -C "$src" submodule update --init --recursive --depth 1 --jobs 8
    [ "$(git -C "$src" rev-parse HEAD)" = "$upstream_sha" ]
    [ "$(cat "$src/VERSION")" = "$version" ]
    [ -z "$(git -C "$src" status --porcelain --untracked-files=all)" ]
}

run_tests() {
    cmake --preset osx-debug-asan-tests
    cmake --build --preset osx-debug-asan-tests --parallel "$jobs"
    SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy ASAN_OPTIONS=halt_on_error=1 \
        UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1 \
        ctest --preset osx-debug-asan-tests --no-tests=error --parallel "$jobs"
}

build_app() {
    python3 -m unittest discover -s tests/packaging
    python3 -m unittest discover -s tests/build_tools
    cmake --preset osx-release
    cmake --build --preset osx-release --target orion2re-app --parallel "$jobs"
}

make_notes() {
    python3 -I tools/release_plan.py notes --kind "$kind" --repo "$REPO" --upstream-repo "$UPSTREAM" --version "$version" \
        --upstream-sha "$upstream_sha" --upstream-tag "$upstream_tag" --app-sha "$tools_sha" \
        --min-os-intel "$min_os_intel" --min-os-arm "$min_os_arm" --output "$1"
}

cmd_build() {
    kind=${1:-}
    local want=${2:-} identities plan app dmg name made failed=no tests_pid app_pid args
    [ "$kind" = release ] || { [ "$kind" = main ] && [ -z "$want" ]; } || die "usage: $0 build release [X.Y.Z] | build main"
    [ "$(uname -sm)" = "Darwin arm64" ] || die "this needs an Apple silicon Mac"

    step "Checking the certificate, the tools and the source"
    identities=$(security find-identity -v -p codesigning | grep '"Developer ID Application:' || true)
    [ "$(printf '%s\n' "$identities" | grep -c .)" = 1 ] || die "expected exactly one Developer ID Application certificate"
    CODESIGN_IDENTITY=$(printf '%s' "$identities" | awk '{ print $2 }')
    KEYCHAIN_PATH=$(security default-keychain -d user | sed -e 's/^[[:space:]]*"//' -e 's/"$//')
    export CODESIGN_IDENTITY KEYCHAIN_PATH
    xcrun notarytool history --keychain-profile "$NOTARY_PROFILE" >/dev/null || die "no working notary credentials named $NOTARY_PROFILE"
    [ -z "$(git status --porcelain)" ] || die "the tools have uncommitted changes"
    tools_sha=$(git rev-parse HEAD)
    git fetch -q "https://github.com/$REPO" refs/heads/main
    git merge-base --is-ancestor "$tools_sha" FETCH_HEAD || die "push the tools first"
    args=(plan --event workflow_dispatch --ref refs/heads/main --dry-run --kind "$kind" --repo "$REPO" --upstream-repo "$UPSTREAM")
    [ -z "$want" ] || args+=(--version "$want")
    plan=$(python3 -I tools/release_plan.py "${args[@]}")
    version=$(printf '%s\n' "$plan" | field version)
    tag=$(printf '%s\n' "$plan" | field tag)
    upstream_sha=$(printf '%s\n' "$plan" | field upstream_sha)
    upstream_tag=$(printf '%s\n' "$plan" | field upstream_tag)
    [[ "$upstream_sha" =~ ^[0-9a-f]{40}$ ]] && [ -n "$tag" ] || die "the plan is incomplete"
    # The plan is a dry run, which always builds; the rule of release_plan.py's decide_main applies here too.
    [ "$kind" = release ] || [ "v$version" != "$upstream_tag" ] ||
        die "upstream main still says $version, the latest release; pre-releases start again when upstream raises VERSION"
    mkdir -p out
    work=$(mktemp -d "$here/out/$tag-XXXXXX")
    src="$work/src"
    mkdir "$work/logs" "$work/stage" "$work/dist"
    echo "$tag from upstream $upstream_sha, folder $work"
    logged source get_source

    step "Testing and building (logs in $work/logs)"
    # Two builds at once, sharing the processor cores.
    jobs=$(( $(sysctl -n hw.ncpu) / 2 ))
    export jobs ORION2RE_GAME_DIR='' CC=/usr/bin/clang CXX=/usr/bin/clang++
    export -f run_tests build_app
    cd "$src"
    logged tests bash -euo pipefail -c run_tests & tests_pid=$!
    logged app bash -euo pipefail -c build_app & app_pid=$!
    # On a failure the other build is left to finish, so nothing keeps running in the background.
    wait "$tests_pid" || failed=yes
    wait "$app_pid" || failed=yes
    cd "$here"
    [ "$failed" = no ] || die "tests or build failed; nothing was signed"
    grep 'tests passed' "$work/logs/tests.log"

    step "Signing and notarizing"
    made="$src/out/build/Darwin/osx-release/$APP"
    app="$work/stage/$APP"
    ditto --norsrc --noextattr --noqtn --noacl "$made" "$app"
    logged verify-app tools/sign_macos_app.sh verify-contents "$app"
    min_os_intel=$(tools/sign_macos_app.sh min-os "$app" x86_64)
    min_os_arm=$(tools/sign_macos_app.sh min-os "$app" arm64)
    # Upstream's minimums (its ci.yml). This Mac's Xcode must not raise them unnoticed.
    [ "$min_os_intel $min_os_arm" = "10.15 11.0" ] || die "the minimum macOS versions are $min_os_intel and $min_os_arm, not 10.15 and 11.0"
    logged sign-app tools/sign_macos_app.sh sign "$app"
    logged notarize-app tools/sign_macos_app.sh notarize "$app"
    name="Orion2-Redone-$version-macos-universal2.dmg"
    [ "$kind" = release ] || name="Orion2-Redone-${tag#v}-macos-universal2.dmg"
    dmg="$work/dist/$name"
    logged make-dmg tools/sign_macos_app.sh make-dmg "$app" "$dmg"
    logged sign-dmg tools/sign_macos_app.sh sign-dmg "$dmg"
    logged notarize-dmg tools/sign_macos_app.sh notarize "$dmg"
    logged check-dmg tools/sign_macos_app.sh check-dmg "$dmg" signed
    (cd "$work/dist" && shasum -a 256 "$name" > "$name.sha256")
    logged notes make_notes "$work/notes.md"
    [ "$(field tag < "$work/logs/notes.log")" = "$tag" ] || die "the tag changed during the build; build again"
    printf '%s\n' "kind=$kind" "tag=$tag" "version=$version" "upstream_sha=$upstream_sha" "upstream_tag=$upstream_tag" \
        "tools_sha=$tools_sha" "min_os_intel=$min_os_intel" "min_os_arm=$min_os_arm" "image=$name" \
        "sha256=$(sha256 "$dmg")" > "$work/release.txt"
    # Only this run's own source and staging copy; the image, notes and logs stay.
    rm -rf "$src" "$work/stage"

    step "Done. Nothing was published."
    echo "Disk image: $dmg"
    echo "Notes:      $work/notes.md"
    echo "Next:       tools/release_local.sh publish '$work'"
}

cmd_publish() {
    local folder=${1:-} confirmed=${2:-} info dmg title out flags
    [ -n "$folder" ] && [ -f "$folder/release.txt" ] || die "give the folder that 'build' printed"
    info=$(cat "$folder/release.txt")
    for name in kind tag version upstream_sha upstream_tag tools_sha min_os_intel min_os_arm; do
        printf -v "$name" '%s' "$(printf '%s\n' "$info" | field "$name")"
    done
    dmg="$folder/dist/$(printf '%s\n' "$info" | field image)"
    [ "$(sha256 "$dmg")" = "$(printf '%s\n' "$info" | field sha256)" ] || die "the disk image changed since it was built"
    tools/sign_macos_app.sh check-dmg "$dmg" signed >/dev/null
    # The tag, the notes and Latest again, from the live releases. This stops if the tag exists.
    out=$(make_notes "$folder/notes.md")
    [ "$(printf '%s\n' "$out" | field tag)" = "$tag" ] || die "another release was published since this build; build again"
    if [ "$kind" = main ]; then
        title="Orion2 Redone $version pre-release ${tag##*.} for macOS (unofficial)"
        flags=(--prerelease --latest=false)
    else
        title="Orion2 Redone $version for macOS (unofficial)"
        flags=("--latest=$(printf '%s\n' "$out" | field latest)")
    fi
    printf '%s\n' "Repository: $REPO" "Tag:        $tag at $tools_sha" "Title:      $title (${flags[*]})" \
        "File:       $dmg" "Notes:      $folder/notes.md"
    if [ -z "$confirmed" ]; then
        echo "Nothing was published. To publish: tools/release_local.sh publish '$folder' $tag"
        return
    fi
    [ "$confirmed" = "$tag" ] || die "the tag to publish is $tag, not $confirmed"
    gh release create "$tag" --repo "$REPO" --target "$tools_sha" "${flags[@]}" --title "$title" \
        --notes-file "$folder/notes.md" "$dmg" "$dmg.sha256"
}

command=${1:-}
[ -n "$command" ] || die "usage: $0 build release [X.Y.Z] | build main | publish FOLDER [TAG]"
shift
case $command in
    build) cmd_build "$@" ;;
    publish) cmd_publish "$@" ;;
    *) die "unknown command: $command" ;;
esac
