#! /bin/sh

# Check if the folder name is exactly "LoopFollow"
FOLDER_NAME=$(basename "${SRCROOT}")
if [ "${FOLDER_NAME}" != "LoopFollow" ]; then
    echo "Skipping swiftformat: This script only runs in the LoopFollow directory, not in '${FOLDER_NAME}'"
    exit 0
fi

function assertEnvironment {
	if [ -z $1 ]; then 
		echo $2
		exit 127
	fi
}

assertEnvironment "${SRCROOT}" "Please set SRCROOT to project root folder"

unset SDKROOT

set -- "${SRCROOT}" \
--header "LoopFollow\n{file}" \
--exclude Pods,Generated,R.generated.swift,fastlane/swift,Dependencies,dexcom-share-client-swift

if [ -n "${LOOPFOLLOW_SWIFTFORMAT_DIR:-}" ]; then
    version=$(sed -n 's/.*\.exact("\([^"]*\)").*/\1/p' "${SRCROOT}/BuildTools/Package.swift")
    binary="${LOOPFOLLOW_SWIFTFORMAT_DIR}/${version}/swiftformat"
    if [ -n "$version" ] && [ -x "$binary" ] && [ "$("$binary" --version)" = "$version" ]; then
        echo "Using installed SwiftFormat ${version}"
        "$binary" "$@"
        exit $?
    fi
    echo "warning: Installed SwiftFormat for version '${version}' unavailable; using Swift Package Manager"
fi

swift run -c release --package-path BuildTools swiftformat "$@"
