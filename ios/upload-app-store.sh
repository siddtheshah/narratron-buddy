#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" == --help && "$#" == 1 ]]; then
    printf 'Usage: [APPLE_TEAM_ID=team-id] [APPLE_BUNDLE_ID=bundle-id] %s\n' "$0"
    printf 'Archive the Release build and upload it to App Store Connect using your Xcode account.\n'
    exit 0
fi
if [[ "$#" != 0 ]]; then
    printf 'Unexpected arguments. Run %s --help for usage.\n' "$0" >&2
    exit 2
fi

repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
project="$repo_dir/ios/Narratron.xcodeproj"
team_id="${APPLE_TEAM_ID:-}"
if [[ -z "$team_id" ]]; then
    build_settings="$(xcodebuild -project "$project" -target Narratron \
        -configuration Release -sdk iphoneos -showBuildSettings -json)"
    team_id="$(printf '%s\n' "$build_settings" | \
        plutil -extract 0.buildSettings.DEVELOPMENT_TEAM raw -o - -)" || team_id=""
fi
if [[ -z "$team_id" ]]; then
    printf 'Select a development team for Narratron in Xcode or set APPLE_TEAM_ID.\n' >&2
    exit 1
fi

release_dir="$repo_dir/output/ios"
mkdir -p "$release_dir"
run_dir="$(mktemp -d "$release_dir/upload.XXXXXXXX")"
archive_path="$run_dir/Narratron.xcarchive"
export_options="$run_dir/ExportOptions.plist"

cat > "$export_options" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>method</key>
    <string>app-store-connect</string>
    <key>destination</key>
    <string>upload</string>
    <key>signingStyle</key>
    <string>automatic</string>
    <key>manageAppVersionAndBuildNumber</key>
    <true/>
</dict>
</plist>
PLIST
plutil -insert teamID -string "$team_id" "$export_options"

archive_settings=("DEVELOPMENT_TEAM=$team_id")
if [[ -n "${APPLE_BUNDLE_ID:-}" ]]; then
    archive_settings+=("NARRATRON_BUNDLE_IDENTIFIER=$APPLE_BUNDLE_ID")
fi

# Xcode applies distribution signing during export.
printf 'Archiving Narratron. Build files and logs: %s\n' "$run_dir"
xcodebuild archive -project "$project" -scheme Narratron \
    -configuration Release -destination 'generic/platform=iOS' \
    -archivePath "$archive_path" -derivedDataPath "$run_dir/DerivedData" \
    CODE_SIGNING_ALLOWED=NO "${archive_settings[@]}" 2>&1 | tee "$run_dir/archive.log"

app_info="$archive_path/Products/Applications/Narratron.app/Info.plist"
if ! configuration="$(plutil -extract NarratronBuildConfiguration raw -o - "$app_info")" \
    || [[ "$configuration" != Release ]]; then
    printf 'Upload stopped because the archived Narratron app is not marked as a Release build.\n' >&2
    exit 1
fi

printf 'Signing and uploading the Narratron archive to App Store Connect.\n'
xcodebuild -exportArchive -archivePath "$archive_path" \
    -exportOptionsPlist "$export_options" -allowProvisioningUpdates \
    2>&1 | tee "$run_dir/upload.log"

printf 'Upload finished. App Store Connect will display the build after processing.\n'
