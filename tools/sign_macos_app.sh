#!/bin/bash
# Signing helpers for .github/workflows/release.yml (macOS, bash 3.2).
# Secrets arrive only through environment variables of the step that needs them.
set -euo pipefail

BUNDLE_ID=org.orion2re.game
tools_dir=$(cd "$(dirname "$0")" && pwd)
# Every temporary file, including key material, lives here and is removed on exit.
work_root=$(mktemp -d)
mounted=""
cleanup_on_exit() {
    [ -z "$mounted" ] || detach_retry "$mounted" || true
    rm -rf "$work_root"
}
trap cleanup_on_exit EXIT

die() { echo "error: $*" >&2; exit 1; }

# retry COMMAND...: hdiutil often reports "Resource busy" on runners.
retry() {
    local attempt
    for attempt in 1 2 3 4 5; do
        "$@" && return 0
        echo "attempt $attempt of '$1 $2' failed; retrying" >&2
        sleep 3
    done
    return 1
}

detach_retry() {
    local mp=$1
    mounted=""
    retry hdiutil detach "$mp" || hdiutil detach -force "$mp"
}

# require-env NAME...: fail early, naming every missing variable.
cmd_require_env() {
    local missing="" name
    for name in "$@"; do
        [ -n "${!name:-}" ] || missing="$missing $name"
    done
    [ -z "$missing" ] || die "missing required secrets:$missing"
}

# verify-contents APP: the pre-signing verifier ignores nothing, so check a copy without the signature folder.
cmd_verify_contents() {
    local app=$1 scratch mods="" mod
    scratch=$(mktemp -d "$work_root/XXXXXX")
    ditto "$app" "$scratch/app"
    # The signature folder and the stapled ticket are added after the build.
    rm -rf "$scratch/app/Contents/_CodeSignature" "$scratch/app/Contents/CodeResources"
    for mod in "$scratch"/app/Contents/Resources/data/mods/*.zip; do
        [ -e "$mod" ] || continue
        mods="$mods --mod $(basename "$mod" .zip)"
    done
    # shellcheck disable=SC2086
    python3 -I "$tools_dir/verify_standalone_app.py" "$scratch/app" $mods
    if [ -n "$(find "$app" -iname '*.lbx')" ]; then
        die "an original game file (*.LBX) is inside the app"
    fi
}

# min-os APP ARCH: the minimum macOS version recorded for x86_64 or arm64. Fails if the app lacks that slice.
cmd_min_os() {
    local exe="$1/Contents/MacOS/orion2re" arch=$2 info version
    lipo "$exe" -verify_arch "$arch" || die "the app does not support $arch"
    info=$(otool -arch "$arch" -l "$exe")
    version=$(printf '%s\n' "$info" | awk '$1 == "minos" && !found { print $2; found = 1 }')
    [[ "$version" =~ ^[0-9]+(\.[0-9]+){0,2}$ ]] || die "could not read the minimum macOS version for $arch"
    printf '%s\n' "$version"
}

# keychain: needs KEYCHAIN_PATH, MACOS_CERT_P12_BASE64, MACOS_CERT_PASSWORD, APPLE_TEAM_ID.
cmd_keychain() {
    cmd_require_env KEYCHAIN_PATH MACOS_CERT_P12_BASE64 MACOS_CERT_PASSWORD APPLE_TEAM_ID
    local password p12 identities hash name existing line
    password=$(openssl rand -hex 24)
    p12="$work_root/cert.p12"
    ( umask 077; printf '%s' "$MACOS_CERT_P12_BASE64" | base64 --decode > "$p12" )
    # Keep the runner's keychain search list so cleanup can restore it exactly.
    security list-keychains -d user | sed -e 's/^[[:space:]]*"//' -e 's/"$//' > "$RUNNER_TEMP/keychains.orig"
    security create-keychain -p "$password" "$KEYCHAIN_PATH"
    security set-keychain-settings -lut 3600 "$KEYCHAIN_PATH"
    security unlock-keychain -p "$password" "$KEYCHAIN_PATH"
    security import "$p12" -P "$MACOS_CERT_PASSWORD" -f pkcs12 -k "$KEYCHAIN_PATH" -T /usr/bin/codesign
    security set-key-partition-list -S apple-tool:,apple: -s -k "$password" "$KEYCHAIN_PATH" >/dev/null
    # Make the keychain visible to codesign (certificate chain lookup) ahead of the others.
    existing=()
    while IFS= read -r line; do [ -z "$line" ] || existing+=("$line"); done < "$RUNNER_TEMP/keychains.orig"
    security list-keychains -d user -s "$KEYCHAIN_PATH" ${existing[@]+"${existing[@]}"}
    # A p12 may hold several identities: keep the Developer ID Application ones of this team.
    identities=$(security find-identity -v -p codesigning "$KEYCHAIN_PATH" |
        grep "Developer ID Application:.*($APPLE_TEAM_ID)\"" || true)
    [ "$(printf '%s\n' "$identities" | grep -c .)" = 1 ] ||
        die "expected exactly one valid Developer ID Application identity for team $APPLE_TEAM_ID in the certificate"
    hash=$(printf '%s' "$identities" | awk '{ print $2 }')
    name=$(printf '%s' "$identities" | sed 's/^[^"]*"\(.*\)".*$/\1/')
    case $name in
        *"($APPLE_TEAM_ID)") ;;
        *) die "the certificate's team does not match APPLE_TEAM_ID" ;;
    esac
    echo "Using identity: $name"
    echo "CODESIGN_IDENTITY=$hash" >> "$GITHUB_ENV"
}

# sign APP: needs KEYCHAIN_PATH and CODESIGN_IDENTITY.
cmd_sign() {
    cmd_require_env KEYCHAIN_PATH CODESIGN_IDENTITY
    codesign --force --options runtime --timestamp --identifier "$BUNDLE_ID" \
        --keychain "$KEYCHAIN_PATH" --sign "$CODESIGN_IDENTITY" "$1"
    codesign --verify --strict --deep --verbose=2 "$1"
}

# notarize APP|DMG: needs NOTARY_PROFILE (credentials saved in the keychain, for local releases), or
# NOTARY_KEY_P8_BASE64, NOTARY_KEY_ID and NOTARY_ISSUER_ID. Staples on success.
cmd_notarize() {
    local app=$1 scratch id status submit auth
    scratch=$(mktemp -d "$work_root/XXXXXX")
    if [ -n "${NOTARY_PROFILE:-}" ]; then
        auth=(--keychain-profile "$NOTARY_PROFILE")
    else
        cmd_require_env NOTARY_KEY_P8_BASE64 NOTARY_KEY_ID NOTARY_ISSUER_ID
        ( umask 077; printf '%s' "$NOTARY_KEY_P8_BASE64" | base64 --decode > "$scratch/key.p8" )
        auth=(--key "$scratch/key.p8" --key-id "$NOTARY_KEY_ID" --issuer "$NOTARY_ISSUER_ID")
    fi
    submit=$app
    case $app in
        *.dmg) ;;
        *)
            submit="$scratch/submit.zip"
            ditto -c -k --keepParent --norsrc --noextattr --noqtn --noacl "$app" "$submit"
            ;;
    esac
    xcrun notarytool submit "$submit" "${auth[@]}" --wait --output-format json > "$scratch/result.json" || true
    cat "$scratch/result.json"
    status=$(plutil -extract status raw -o - "$scratch/result.json" 2>/dev/null || true)
    id=$(plutil -extract id raw -o - "$scratch/result.json" 2>/dev/null || true)
    if [ "$status" != Accepted ]; then
        [ -z "$id" ] || xcrun notarytool log "$id" "${auth[@]}" || true
        die "notarization status is '${status:-unknown}', not Accepted"
    fi
    xcrun stapler staple "$app"
    xcrun stapler validate "$app"
}

# check_app APP [signed]: the full checks on an app bundle.
check_app() {
    local app=$1 mode=${2:-adhoc} details
    cmd_verify_contents "$app"
    codesign --verify --strict --deep --verbose=2 "$app"
    if [ "$mode" = signed ]; then
        xcrun stapler validate "$app"
        details=$(spctl --assess --type execute --verbose=4 "$app" 2>&1) || { echo "$details" >&2; die "spctl rejected the app"; }
        echo "$details"
        case $details in *"source=Notarized Developer ID"*) ;; *) die "spctl did not report a notarized Developer ID" ;; esac
        details=$(codesign -dv "$app" 2>&1)
        case $details in *"Identifier=$BUNDLE_ID"*) ;; *) die "unexpected bundle identifier" ;; esac
        case $details in *"flags="*"runtime"*) ;; *) die "hardened runtime is missing" ;; esac
    fi
}

# check-zip ZIP: unzip into a fresh folder and verify the app.
cmd_check_zip() {
    local scratch app
    scratch=$(mktemp -d "$work_root/XXXXXX")
    ditto -x -k "$1" "$scratch"
    app="$scratch/Orion2 Redone.app"
    [ -d "$app" ] || die "the zip does not contain 'Orion2 Redone.app'"
    check_app "$app"
}

# make-dmg APP DMG: the app, an Applications shortcut, and the committed window
# layout (tools/dmg). HFS+ is read by every macOS version and keeps this small
# image simple; UDZO is the widely read compressed format.
cmd_make_dmg() {
    local app=$1 dmg=$2 stage
    [ -d "$app" ] || die "no such app: $app"
    stage=$(mktemp -d "$work_root/XXXXXX")
    ditto --norsrc --noextattr --noqtn --noacl "$app" "$stage/Orion2 Redone.app"
    ln -s /Applications "$stage/Applications"
    mkdir "$stage/.background"
    cp "$tools_dir/dmg/background.tiff" "$stage/.background/background.tiff"
    cp "$tools_dir/dmg/DS_Store" "$stage/.DS_Store"
    rm -f "$dmg"
    retry hdiutil create -volname "Orion2 Redone" -srcfolder "$stage" -fs HFS+ -format UDZO -ov "$dmg"
}

# sign-dmg DMG: needs KEYCHAIN_PATH and CODESIGN_IDENTITY.
cmd_sign_dmg() {
    cmd_require_env KEYCHAIN_PATH CODESIGN_IDENTITY
    codesign --force --timestamp --keychain "$KEYCHAIN_PATH" --sign "$CODESIGN_IDENTITY" "$1"
}

# Runs in a subshell with errexit on, with the image mounted at $1.
check_mounted_dmg() {
    local mp=$1 mode=$2 listing
    # shellcheck disable=SC2012
    listing=$(ls -A "$mp" | LC_ALL=C sort)
    [ "$listing" = "$(printf '.DS_Store\n.background\nApplications\nOrion2 Redone.app')" ] ||
        die "unexpected disk image contents: $(printf '%s' "$listing" | tr '\n' '|')"
    [ "$(ls -A "$mp/.background")" = background.tiff ] || die "unexpected contents of .background"
    [ -L "$mp/Applications" ] && [ "$(readlink "$mp/Applications")" = /Applications ] ||
        die "Applications is not a symlink to /Applications"
    [ -d "$mp/Orion2 Redone.app" ] && [ ! -L "$mp/Orion2 Redone.app" ] || die "the app is missing or a symlink"
    check_app "$mp/Orion2 Redone.app" "$mode"
}

# check-dmg DMG [signed]: verify the image, then mount it read-only and check what users get.
cmd_check_dmg() {
    local dmg=$1 mode=${2:-adhoc} mp details rc
    hdiutil verify "$dmg"
    if [ "$mode" = signed ]; then
        codesign --verify --verbose=2 "$dmg"
        xcrun stapler validate "$dmg"
        details=$(spctl -a -t open --context context:primary-signature -vv "$dmg" 2>&1) || { echo "$details" >&2; die "spctl rejected the disk image"; }
        echo "$details"
        case $details in *"source=Notarized Developer ID"*) ;; *) die "spctl did not report a notarized Developer ID for the disk image" ;; esac
    fi
    mp=$(mktemp -d "$work_root/XXXXXX")
    retry hdiutil attach -readonly -nobrowse -noautoopen -mountpoint "$mp" "$dmg"
    mounted=$mp
    set +e
    ( set -e; check_mounted_dmg "$mp" "$mode" )
    rc=$?
    set -e
    detach_retry "$mp"
    [ "$rc" = 0 ] || die "the disk image checks failed"
}

# cleanup: always safe to run; removes the keychain.
cmd_cleanup() {
    local line restore=()
    if [ -n "${RUNNER_TEMP:-}" ] && [ -f "$RUNNER_TEMP/keychains.orig" ]; then
        while IFS= read -r line; do [ -z "$line" ] || restore+=("$line"); done < "$RUNNER_TEMP/keychains.orig"
        security list-keychains -d user -s ${restore[@]+"${restore[@]}"} || true
        rm -f "$RUNNER_TEMP/keychains.orig"
    fi
    [ -z "${KEYCHAIN_PATH:-}" ] || security delete-keychain "$KEYCHAIN_PATH" 2>/dev/null || true
}

command=${1:-}
[ -n "$command" ] || die "usage: $0 require-env|verify-contents|min-os|keychain|sign|notarize|check-zip|make-dmg|sign-dmg|check-dmg|cleanup ..."
shift
case $command in
    require-env) cmd_require_env "$@" ;;
    verify-contents) cmd_verify_contents "$@" ;;
    min-os) cmd_min_os "$@" ;;
    keychain) cmd_keychain ;;
    sign) cmd_sign "$@" ;;
    notarize) cmd_notarize "$@" ;;
    check-zip) cmd_check_zip "$@" ;;
    make-dmg) cmd_make_dmg "$@" ;;
    sign-dmg) cmd_sign_dmg "$@" ;;
    check-dmg) cmd_check_dmg "$@" ;;
    cleanup) cmd_cleanup ;;
    *) die "unknown command: $command" ;;
esac
