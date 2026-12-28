#!/usr/bin/env python3
"""Apply the macOS 12 compatibility patches to a remote-buddy source tree.

Usage: python3 patch.py <path-to-source-root>
The upstream tree is expected at commit 4875b7a0d33b95929ec86a538afd9da566262784.
Every patch is idempotent and fails loudly when its anchor is missing, so a
drifted upstream can never silently produce an unpatched build.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve()
assert (ROOT / "Package.swift").is_file(), f"not a source root: {ROOT}"


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new in text:
        print(f"[skip] already patched: {path}")
        return
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"anchor matched {count} times in {path}:\n{old[:200]}")
    path.write_text(text.replace(old, new), encoding="utf-8")
    print(f"[ok] {path}: {old.splitlines()[0][:80]!r} -> patched")


def replace_regex(path: Path, pattern: str, new: str, label: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new.strip() in text:
        print(f"[skip] already patched: {path} ({label})")
        return
    patched, count = re.subn(pattern, lambda _m: new, text, count=1, flags=re.DOTALL)
    if count != 1:
        raise SystemExit(f"regex {label} matched {count} times in {path}")
    path.write_text(patched, encoding="utf-8")
    print(f"[ok] {path}: {label}")


# ---------------------------------------------------------------- 1. SwiftPM
pkg = ROOT / "Package.swift"
replace_once(pkg, "platforms: [.macOS(.v14)]", "platforms: [.macOS(.v12)]")

# ------------------------------------------------------- 2. App Info.plist
plist = ROOT / "Resources/Info.plist"
replace_once(
    plist,
    "<key>LSMinimumSystemVersion</key>\n\t<string>14.0</string>",
    "<key>LSMinimumSystemVersion</key>\n\t<string>12.0</string>",
)

# --------------------------------------- 3. @Observable -> ObservableObject
state = ROOT / "Sources/RemoteBuddy/Settings/MappingEditorState.swift"
replace_once(state, "import Observation\n", "import Combine\n")
replace_once(
    state,
    "@MainActor @Observable\nfinal class MappingEditorSession {\n    var draft: MappingDraft?",
    "@MainActor\nfinal class MappingEditorSession: ObservableObject {\n    @Published var draft: MappingDraft?",
)

model = ROOT / "Sources/RemoteBuddy/App/Coordination/BridgeAppModel.swift"
replace_once(
    model,
    "    private var remoteDiscoverySettingsCancellable: AnyCancellable?\n",
    "    private var remoteDiscoverySettingsCancellable: AnyCancellable?\n"
    "    private var mappingEditorCancellable: AnyCancellable?\n",
)
replace_once(
    model,
    "        settings.cancelPendingVoiceModeChange = { [weak self] in\n",
    "        mappingEditorCancellable = mappingEditor.objectWillChange\n"
    "            .sink { [weak self] _ in self?.objectWillChange.send() }\n"
    "        settings.cancelPendingVoiceModeChange = { [weak self] in\n",
)

# ------------------------------------------- 4. ContentUnavailableView (x2)
conn = ROOT / "Sources/RemoteBuddy/Settings/SettingsView.Connection.swift"
conn_replacement = """VStack(spacing: 10) {
                            Image(systemName: "appletvremote.gen4")
                                .font(.system(size: 40))
                                .foregroundStyle(.secondary)
                            Text(localization.text("connection.empty.title"))
                                .font(.headline)
                            Text(localization.text("connection.empty.detail"))
                                .font(.callout)
                                .foregroundStyle(.secondary)
                                .multilineTextAlignment(.center)
                        }"""
replace_regex(
    conn,
    r'ContentUnavailableView\(\s*localization\.text\("connection\.empty\.title"\),\s*'
    r'systemImage: "appletvremote\.gen4",\s*description: Text\(localization\.text\("connection\.empty\.detail"\)\)\s*\)',
    conn_replacement,
    "connection-empty ContentUnavailableView",
)

mapping = ROOT / "Sources/RemoteBuddy/Settings/SettingsView.MappingPage.swift"
mapping_replacement = """VStack(spacing: 12) {
            Image(systemName: "appletvremote.gen4")
                .font(.system(size: 40))
                .foregroundStyle(.secondary)
            Text(localization.text("button_mapping.empty.title"))
                .font(.headline)
            Text(localization.text("button_mapping.empty.detail"))
                .font(.callout)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
            Button {
                SettingsPageBehavior.beginDeviceSetup(settings: settings)
            } label: {
                Label(localization.text("connection.action.add_device"), systemImage: "plus")
            }
            .compatibilityButtonStyle(.prominent)
            .controlSize(.large)
            .disabled(model.isStreaming)
            .accessibilityIdentifier("button-mapping.empty.add-device")
        }
        .frame(maxWidth: .infinity, minHeight: 260)"""
replace_regex(
    mapping,
    r'ContentUnavailableView \{\s*Label\(localization\.text\("button_mapping\.empty\.title"\), '
    r'systemImage: "appletvremote\.gen4"\)\s*\} description: \{\s*'
    r'Text\(localization\.text\("button_mapping\.empty\.detail"\)\)\s*\} actions: \{.*?\}\s*'
    r'\.frame\(maxWidth: \.infinity, minHeight: 260\)',
    mapping_replacement,
    "mapping-empty ContentUnavailableView",
)

# ----------------------------------- 5. two-parameter onChange -> compat shim
swift_files = sorted((ROOT / "Sources").rglob("*.swift"))
changed = 0
for path in swift_files:
    text = path.read_text(encoding="utf-8")
    if ".onChange(of:" in text:
        path.write_text(text.replace(".onChange(of:", ".rbOnChange(of:"), encoding="utf-8")
        changed += 1
print(f"[ok] renamed .onChange(of:) -> .rbOnChange(of:) in {changed} files")

compat = ROOT / "Sources/RemoteBuddy/Settings/RBOnChangeCompat.swift"
compat.write_text(
    '''import SwiftUI

/// macOS 12-13 compatibility shim for the two-parameter `onChange(of:)` introduced in macOS 14.
struct RBOnChangeModifier<Value: Equatable>: ViewModifier {
    let value: Value
    let action: (Value, Value) -> Void

    @State private var previous: Value

    init(value: Value, action: @escaping (Value, Value) -> Void) {
        self.value = value
        self.action = action
        _previous = State(initialValue: value)
    }

    func body(content: Content) -> some View {
        content.onChange(of: value) { newValue in
            let oldValue = previous
            guard oldValue != newValue else { return }
            previous = newValue
            action(oldValue, newValue)
        }
    }
}

extension View {
    func rbOnChange<Value: Equatable>(of value: Value, _ action: @escaping (Value, Value) -> Void) -> some View {
        modifier(RBOnChangeModifier(value: value, action: action))
    }
}
''',
    encoding="utf-8",
)
print(f"[ok] wrote {compat}")

# ----------------------------------------------- 6. build scripts (app)
build_app = ROOT / "scripts/build-app.sh"
replace_once(
    build_app,
    'release_metadata="$(scripts/release-metadata.sh)"\n'
    "while IFS='=' read -r key value; do\n"
    "    case \"$key\" in\n"
    "        RELEASE_TAG|RELEASE_BUNDLE_VERSION|RELEASE_COMMIT_COUNT|RELEASE_PACKAGE_VERSION)\n"
    '            export "$key=$value" ;;\n'
    "    esac\n"
    'done <<< "$release_metadata"\n'
    ': "${RELEASE_TAG:?Release metadata is required}"\n',
    'export RELEASE_TAG="${RELEASE_TAG:-v26-12-28.1245-macos12}"\n'
    'export RELEASE_BUNDLE_VERSION="${RELEASE_BUNDLE_VERSION:-26.12.28}"\n'
    'export RELEASE_COMMIT_COUNT="${RELEASE_COMMIT_COUNT:-1245}"\n'
    'export RELEASE_PACKAGE_VERSION="${RELEASE_PACKAGE_VERSION:-26.12.28.1245}"\n',
)
replace_once(
    build_app,
    '/usr/libexec/PlistBuddy -c "Set :SUFeedURL https://remote.zfdang.com/appcast-$RELEASE_ARCH_LABEL.xml" "$app/Contents/Info.plist"',
    '/usr/libexec/PlistBuddy -c "Set :SUFeedURL https://127.0.0.1:9/remote-buddy-macos12-disabled.xml" "$app/Contents/Info.plist"',
)

# -------------------------------------------- 7. build scripts (driver)
build_driver = ROOT / "scripts/build-driver.sh"
replace_once(build_driver, "-mmacosx-version-min=14.0", "-mmacosx-version-min=12.0")

print("all patches applied")
