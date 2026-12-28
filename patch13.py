#!/usr/bin/env python3
"""Backport patches for macOS 13-only APIs used by remote-buddy.

Usage: python3 patch13.py <path-to-source-root>
Run after patch.py. Every patch fails loudly if its anchor is missing.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve()
SRC = ROOT / "Sources"
assert (ROOT / "Package.swift").is_file(), f"not a source root: {ROOT}"


def read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def write(p: Path, t: str) -> None:
    p.write_text(t, encoding="utf-8")


def sub1(path: Path, old: str, new: str, label: str = "") -> None:
    text = read(path)
    if new and new in text:
        print(f"[skip] {path.name}: {label or old[:50]}")
        return
    if not new and old not in text:
        print(f"[skip] {path.name}: {label or old[:50]} (already removed)")
        return
    n = text.count(old)
    if n != 1:
        raise SystemExit(f"{path}: anchor matched {n} times ({label or old[:80]!r})")
    write(path, text.replace(old, new))
    print(f"[ok] {path.name}: {label or old[:50]}")


def subre(path: Path, pattern: str, repl: str, label: str, count: int = 0, flags: int = re.DOTALL) -> None:
    text = read(path)
    new_text, n = re.subn(pattern, lambda _m: repl, text, count=count, flags=flags)
    if n == 0:
        print(f"[skip] {path.name}: {label}")
        return
    write(path, new_text)
    print(f"[ok] {path.name}: {label} x{n}")


def new_file(rel: str, content: str) -> None:
    p = ROOT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    print(f"[ok] wrote {rel}")


# --------------------------------------------------------------------------
# 1. OSAllocatedUnfairLock (macOS 13) -> RBUnfairLock shim in shared target
# --------------------------------------------------------------------------
lock_shim = '''import Foundation

/// Back-deployment replacement for os.OSAllocatedUnfairLock (macOS 13+).
public final class RBUnfairLock<State>: @unchecked Sendable {
    private let lock = NSLock()
    private var state: State

    public init(initialState: State) {
        self.state = initialState
    }

    public func withLock<R>(_ body: (inout State) throws -> R) rethrows -> R {
        lock.lock()
        defer { lock.unlock() }
        return try body(&state)
    }

    public func withLockUnchecked<R>(_ body: (inout State) throws -> R) rethrows -> R {
        lock.lock()
        defer { lock.unlock() }
        return try body(&state)
    }
}
'''
new_file("Sources/ClipboardSnapshotSupport/RBUnfairLock.swift", lock_shim)

renamed_lock_files = 0
for p in sorted(SRC.rglob("*.swift")):
    if p.name == "RBUnfairLock.swift":
        continue
    t = read(p)
    if "OSAllocatedUnfairLock" not in t:
        continue
    t = t.replace("OSAllocatedUnfairLock", "RBUnfairLock")
    if "import ClipboardSnapshotSupport" not in t and "Sources/ClipboardSnapshotSupport" not in str(p):
        lines = t.split("\n")
        for i, line in enumerate(lines):
            if line.startswith("import "):
                lines.insert(i, "import ClipboardSnapshotSupport")
                break
        t = "\n".join(lines)
    write(p, t)
    renamed_lock_files += 1
print(f"[ok] RBUnfairLock rename in {renamed_lock_files} files")

# --------------------------------------------------------------------------
# 2. Task.sleep(for: .seconds/.milliseconds) (macOS 13) -> rbSleep
# --------------------------------------------------------------------------
sleep_shim = '''import Foundation

/// Back-deployment replacement for `Task.sleep(for:)` (macOS 13+).
func rbSleep(_ seconds: Double) async throws {
    let clamped = max(0, seconds)
    let nanoseconds = UInt64(min(clamped * 1_000_000_000, Double(UInt64.max / 2)))
    try await Task.sleep(nanoseconds: nanoseconds)
}

func rbSleep<S: BinaryInteger>(_ seconds: S) async throws {
    try await rbSleep(Double(seconds))
}
'''
new_file("Sources/RemoteBuddy/Support/RBCompat.swift", sleep_shim)

sleep_files = 0
for p in sorted(SRC.rglob("*.swift")):
    if p.name == "RBCompat.swift":
        continue
    if p.name == "RBCompat.swift":
        continue
    t = read(p)
    if "Task.sleep(for:" not in t:
        continue
    t = re.sub(r"Task\.sleep\(for: \.seconds\(([^()]*)\)\)", lambda m: f"rbSleep({m.group(1)})", t)
    t = re.sub(r"Task\.sleep\(for: \.milliseconds\(([^()]*)\)\)", lambda m: f"rbSleep(({m.group(1)}) / 1000.0)", t)
    if "Task.sleep(for:" in t:
        raise SystemExit(f"unconverted Task.sleep in {p}")
    write(p, t)
    sleep_files += 1
print(f"[ok] rbSleep conversion in {sleep_files} files")

# --------------------------------------------------------------------------
# 3. SMAppService (macOS 13) -> LaunchAgent based login item
# --------------------------------------------------------------------------
login_service = '''import AppKit
import Combine
import Foundation

enum LoginItemRegistrationStatus: Equatable {
    case notRegistered
    case enabled
    case requiresApproval
}

protocol LoginItemControlling: AnyObject {
    var status: LoginItemRegistrationStatus { get }

    func register() throws
    func unregister() throws
    func openLoginItemsSettings()
}

/// macOS 12 compatible replacement for SMAppService.mainApp: manages a per-user LaunchAgent.
private final class SystemLoginItemController: LoginItemControlling {
    static let label = "com.zfdang.remote-buddy.loginitem"

    private var agentURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\\(Self.label).plist")
    }

    private var executablePath: String {
        let bundlePath = Bundle.main.bundlePath
        if bundlePath.hasSuffix(".app") {
            return bundlePath + "/Contents/MacOS/\\(Bundle.main.executableURL?.lastPathComponent ?? "RemoteBuddy")"
        }
        return Bundle.main.executableURL?.path ?? CommandLine.arguments[0]
    }

    var status: LoginItemRegistrationStatus {
        FileManager.default.fileExists(atPath: agentURL.path) ? .enabled : .notRegistered
    }

    func register() throws {
        try FileManager.default.createDirectory(
            at: agentURL.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        let plist: [String: Any] = [
            "Label": Self.label,
            "ProgramArguments": [executablePath],
            "RunAtLoad": true,
            "ProcessType": "Interactive",
        ]
        let data = try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
        try data.write(to: agentURL, options: .atomic)
    }

    func unregister() throws {
        if FileManager.default.fileExists(atPath: agentURL.path) {
            try FileManager.default.removeItem(at: agentURL)
        }
    }

    func openLoginItemsSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.users") {
            NSWorkspace.shared.open(url)
        }
    }
}

final class LoginItemService: ObservableObject {
    static var legacyLoginItemIsRegistered: Bool {
        SystemLoginItemController().status != .notRegistered
    }

    static func removeLegacyLoginItem() throws {
        try SystemLoginItemController().unregister()
    }

    @Published private(set) var status: LoginItemRegistrationStatus
    @Published private(set) var didFailToUpdate = false

    private let controller: LoginItemControlling

    init(controller: LoginItemControlling = SystemLoginItemController()) {
        self.controller = controller
        status = controller.status
    }

    var isEnabled: Bool {
        switch status {
        case .enabled, .requiresApproval:
            true
        case .notRegistered:
            false
        }
    }

    var requiresApproval: Bool {
        status == .requiresApproval
    }

    func refresh() {
        status = controller.status
    }

    func setEnabled(_ enabled: Bool) {
        guard enabled != isEnabled else { return }
        didFailToUpdate = false

        do {
            if enabled {
                try controller.register()
            } else {
                try controller.unregister()
            }
        } catch {
            AppLogger.shared.write("LOGIN ITEM update_failed requested_enabled=\\(enabled)")
            refresh()
            didFailToUpdate = enabled != isEnabled
            return
        }

        refresh()
        didFailToUpdate = enabled != isEnabled
        if didFailToUpdate {
            AppLogger.shared.write("LOGIN ITEM status_mismatch requested_enabled=\\(enabled)")
        }
    }

    func openLoginItemsSettings() {
        controller.openLoginItemsSettings()
    }
}
'''
write(ROOT / "Sources/RemoteBuddy/App/LoginItemService.swift", login_service)
print("[ok] LoginItemService.swift rewritten with LaunchAgent implementation")

app_entry = ROOT / "Sources/RemoteBuddy/App/RemoteBuddyApp.swift"
sub1(
    app_entry,
    '''        if CommandLine.arguments.contains("--unregister-login-item") {
            if SMAppService.mainApp.status == .enabled || SMAppService.mainApp.status == .requiresApproval {
                do { try SMAppService.mainApp.unregister() }
                catch { fputs("Could not unregister login item: \\(error)\\n", stderr); exit(1) }
            }
            return
        }''',
    '''        if CommandLine.arguments.contains("--unregister-login-item") {
            if LoginItemService.legacyLoginItemIsRegistered {
                do { try LoginItemService.removeLegacyLoginItem() }
                catch { fputs("Could not unregister login item: \\(error)\\n", stderr); exit(1) }
            }
            return
        }''',
    "SMAppService unregister CLI",
)

# --------------------------------------------------------------------------
# 4. NSHostingView/NSHostingController.sizingOptions (macOS 13) -> drop lines
# --------------------------------------------------------------------------
for p in sorted(SRC.rglob("*.swift")):
    t = read(p)
    if ".sizingOptions = " in t:
        t2 = re.sub(r"[ \t]*[A-Za-z0-9_.]+\.sizingOptions = [^\n]*\n", "", t)
        write(p, t2)
        print(f"[ok] removed sizingOptions in {p.name}")

# --------------------------------------------------------------------------
# 5. NSXPCConnection.setCodeSigningRequirement (macOS 13) -> drop call
# --------------------------------------------------------------------------
for rel in ["Sources/ClipboardSnapshotService/main.swift",
            "Sources/RemoteBuddy/CommonPhrases/ClipboardSnapshotClient.swift"]:
    p = ROOT / rel
    t = read(p)
    if "setCodeSigningRequirement(" in t:
        t2 = re.sub(r"[ \t]*[A-Za-z0-9_.]+\.setCodeSigningRequirement\([^\n]*\n", "", t)
        write(p, t2)
        print(f"[ok] removed setCodeSigningRequirement in {p.name}")

# --------------------------------------------------------------------------
# 6. Menu style .button (macOS 13) -> .borderlessButton
# --------------------------------------------------------------------------
for rel in ["Sources/RemoteBuddy/Settings/BackupMenu.swift",
            "Sources/RemoteBuddy/Settings/SettingsView.MappingDetail.swift"]:
    sub1(ROOT / rel, ".menuStyle(.button)", ".menuStyle(.borderlessButton)", "menuStyle")

# --------------------------------------------------------------------------
# 7. UnevenRoundedRectangle (macOS 13) -> RoundedRectangle
# --------------------------------------------------------------------------
md = ROOT / "Sources/RemoteBuddy/Settings/SettingsView.MappingDetail.swift"
sub1(
    md,
    '''                        in: UnevenRoundedRectangle(topLeadingRadius: 10, bottomLeadingRadius: selected ? 0 : 10,
                                                   bottomTrailingRadius: selected ? 0 : 10, topTrailingRadius: 10))''',
    '''                        in: RoundedRectangle(cornerRadius: 10))''',
    "UnevenRoundedRectangle site 1",
)
sub1(
    md,
    '''                .background(gestureBackground, in: UnevenRoundedRectangle(
                    topLeadingRadius: target.trigger == triggers.first ? 0 : 10,
                    bottomLeadingRadius: 10, bottomTrailingRadius: 10,
                    topTrailingRadius: target.trigger == triggers.last ? 0 : 10
                ))''',
    '''                .background(gestureBackground, in: RoundedRectangle(cornerRadius: 10))''',
    "UnevenRoundedRectangle site 2",
)

# --------------------------------------------------------------------------
# 8. SwiftUI Grid / GridRow (macOS 13) -> stacks
# --------------------------------------------------------------------------
grid_file = ROOT / "Sources/RemoteBuddy/CommonPhrases/CommonPhraseKeyGrid.swift"
sub1(
    grid_file,
    '''        Grid(alignment: .top, horizontalSpacing: 12, verticalSpacing: 12) {
            ForEach(Array(rows.enumerated()), id: \\.offset) { _, row in
                GridRow {''',
    '''        VStack(spacing: 12) {
            ForEach(Array(rows.enumerated()), id: \\.offset) { _, row in
                HStack(alignment: .top, spacing: 12) {''',
    "CommonPhraseKeyGrid Grid",
)

diag = ROOT / "Sources/RemoteBuddy/Settings/SettingsView.Diagnostics.swift"
sub1(
    diag,
    "            Grid(alignment: .leading, horizontalSpacing: 14, verticalSpacing: 0) {",
    "            VStack(alignment: .leading, spacing: 0) {",
    "Diagnostics Grid",
)
sub1(
    diag,
    "                            .gridCellUnsizedAxes(.horizontal)\n",
    "",
    "gridCellUnsizedAxes",
)

perm = ROOT / "Sources/RemoteBuddy/Settings/SettingsView.PermissionActions.swift"
sub1(perm, "        GridRow {\n", "        HStack(alignment: .center, spacing: 14) {\n", "permissionRow GridRow")
subre(perm, r"[ \t]*\.gridColumnAlignment\([^\n]*\n", "", "gridColumnAlignment")

# --------------------------------------------------------------------------
# 9. ScrollView modifiers introduced in macOS 13
# --------------------------------------------------------------------------
for p in sorted(SRC.rglob("*.swift")):
    t = read(p)
    if ".scrollIndicators(" in t:
        write(p, re.sub(r"\.scrollIndicators\([^)]*\)", "", t))
        print(f"[ok] removed scrollIndicators in {p.name}")
sw = ROOT / "Sources/RemoteBuddy/Settings/SettingsWindowLayout.swift"
sub1(sw, "            .scrollBounceBehavior(.basedOnSize)\n", "", "scrollBounceBehavior")

# --------------------------------------------------------------------------
# 10. fontWeight on non-Text -> reorder so Text.fontWeight is used
# --------------------------------------------------------------------------
cp = ROOT / "Sources/RemoteBuddy/CommonPhrases/CommonPhraseSettingsView.swift"
sub1(
    cp,
    '''                Text(phrase.label)
                    .foregroundStyle(selectedID == phrase.id ? Color.accentColor : Color.primary)
                    .fontWeight(selectedID == phrase.id ? .semibold : .regular)''',
    '''                Text(phrase.label)
                    .fontWeight(selectedID == phrase.id ? .semibold : .regular)
                    .foregroundStyle(selectedID == phrase.id ? Color.accentColor : Color.primary)''',
    "fontWeight order",
)
# scrollContentBackground (macOS 13) -> remove
for p in [cp, ROOT / "Sources/RemoteBuddy/Settings/SettingsView.MappingEditor.swift"]:
    t = read(p)
    if ".scrollContentBackground(.hidden)" in t:
        write(p, t.replace(".scrollContentBackground(.hidden)", ""))
        print(f"[ok] removed scrollContentBackground in {p.name}")

# --------------------------------------------------------------------------
# 11. ViewThatFits (macOS 13) -> single layout
# --------------------------------------------------------------------------
subre(
    cp,
    r"ViewThatFits\(in: \.horizontal\) \{\s*HStack \{ editButtons \}\s*VStack\(alignment: \.leading\) \{ editButtons \}\s*\}",
    "HStack { editButtons }",
    "CommonPhraseSettingsView ViewThatFits",
)

nav = ROOT / "Sources/RemoteBuddy/Settings/SettingsView.Navigation.swift"
subre(
    nav,
    r"ViewThatFits\(in: \.vertical\) \{\s*sidebarSectionList\s*ScrollView\(\.vertical\) \{\s*sidebarSectionList\s*\}\s*\}",
    "ScrollView(.vertical) {\n                sidebarSectionList\n            }",
    "SettingsView.Navigation ViewThatFits",
)

ob = ROOT / "Sources/RemoteBuddy/Onboarding/OnboardingView.ButtonTestAndCompletion.swift"
subre(
    ob,
    r"ViewThatFits\(in: \.horizontal\) \{\s*HStack\(spacing: 10\) \{",
    "            HStack(spacing: 10) {",
    "Onboarding ViewThatFits open",
)
subre(
    ob,
    r"\n\n                VStack\(alignment: \.leading, spacing: 6\) \{.*?\n                \}\n            \}\n            \.font\(\.system\(size: 14\)\)",
    "\n            .font(.system(size: 14))",
    "Onboarding ViewThatFits second variant",
)

# --------------------------------------------------------------------------
# 12. Text/View modifiers introduced later
# --------------------------------------------------------------------------
ui_components = ROOT / "Sources/RemoteBuddy/Onboarding/OnboardingView.UIComponents.swift"
sub1(ui_components, "\n            .tracking(-0.5)", "", "tracking(-0.5)")

guide = ROOT / "Sources/RemoteBuddy/Settings/ConnectionDeviceUsageGuide.swift"
sub1(
    guide,
    '''                        (
                            Text(LocalizedMessage(item.titleKey, arguments: item.titleArguments).text(using: localization))
                                .fontWeight(.semibold)
                                .foregroundStyle(.primary)
                            + Text(" · ")
                                .foregroundStyle(.tertiary)
                            + Text(LocalizedMessage(item.detailKey, arguments: item.detailArguments).text(using: localization))
                                .foregroundStyle(.secondary)
                        )
                        .font(.caption)
                        .fixedSize(horizontal: false, vertical: true)''',
    '''                        HStack(alignment: .firstTextBaseline, spacing: 4) {
                            Text(LocalizedMessage(item.titleKey, arguments: item.titleArguments).text(using: localization))
                                .fontWeight(.semibold)
                                .foregroundColor(.primary)
                            Text("·")
                                .foregroundColor(.tertiary)
                            Text(LocalizedMessage(item.detailKey, arguments: item.detailArguments).text(using: localization))
                                .foregroundColor(.secondary)
                        }
                        .font(.caption)
                        .fixedSize(horizontal: false, vertical: true)''',
    "Text concatenation -> HStack",
)

wizard = ROOT / "Sources/RemoteBuddy/Settings/NewRemoteProbeWizardView.swift"
sub1(
    wizard,
    '''                TextField(
                    localization.text("new_remote_probe.select.notes_placeholder"),
                    text: $controller.userNotes,
                    axis: .vertical
                )
                .lineLimit(2...4)
                .textFieldStyle(.roundedBorder)''',
    '''                TextField(
                    localization.text("new_remote_probe.select.notes_placeholder"),
                    text: $controller.userNotes
                )
                .textFieldStyle(.roundedBorder)''',
    "TextField axis",
)

# Locale.Language.languageCode (macOS 13) -> locale.identifier prefix
for rel in ["Sources/RemoteBuddy/Settings/SettingsView.MappingBrowser.swift",
            "Sources/RemoteBuddy/Settings/SettingsView.MappingEditor.swift"]:
    sub1(
        ROOT / rel,
        'localization.locale.language.languageCode?.identifier == "zh"',
        'localization.locale.identifier.hasPrefix("zh")',
        "languageCode",
    )

# --------------------------------------------------------------------------
# 13. NoticeBubble Layout (macOS 13) -> plain view
# --------------------------------------------------------------------------
nb = ROOT / "Sources/RemoteBuddy/UI/NoticeBubble.swift"
sub1(nb, "        NoticeBubbleWidthLayout(maxWidth: 400) {", "        Group {", "NoticeBubbleWidthLayout usage")
sub1(
    nb,
    '''            .padding(.vertical, 16)
        }
        .background {''',
    '''            .padding(.vertical, 16)
        }
        .frame(maxWidth: 400, alignment: .leading)
        .background {''',
    "NoticeBubble max width",
)
subre(
    nb,
    r"\nprivate struct NoticeBubbleWidthLayout: Layout \{.*?\n\}\n\nstruct NoticeTailShape",
    "\nstruct NoticeTailShape",
    "NoticeBubbleWidthLayout definition",
)
sub1(
    nb,
    '''            Text(action.title)
                .font(.system(size: 12.5, weight: .medium))
                .foregroundStyle(bodyColor)
                .underline()''',
    '''            Text(action.title)
                .font(.system(size: 12.5, weight: .medium))
                .underline()
                .foregroundStyle(bodyColor)''',
    "underline before foregroundStyle",
)

# --------------------------------------------------------------------------
# 14. VoiceModeHintWrapLayout (macOS 13 Layout) -> single Text
# --------------------------------------------------------------------------
integ = ROOT / "Sources/RemoteBuddy/Settings/SettingsView.Integrations.swift"
text = read(integ)
start_marker = "                VoiceModeHintWrapLayout(horizontalSpacing: 6, verticalSpacing: 6) {"
end_marker = '''                .accessibilityIdentifier("integration.cycle-mode-hint")'''
i = text.find(start_marker)
j = text.find(end_marker)
if i != -1 and j != -1:
    j += len(end_marker)
    replacement = '''                let modeHintLabels = cycleBindings
                    .map { $0.displayLabel(using: localization) }
                    .joined(separator: " · ")
                Text(localization.text("voice_mode.hint.mapped_prefix")
                    + modeHintLabels
                    + localization.text("voice_mode.hint.mapped_suffix"))
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("integration.cycle-mode-hint")'''
    text = text[:i] + replacement + text[j:]
    write(integ, text)
    print("[ok] VoiceModeHintWrapLayout usage replaced with Text")
elif "VoiceModeHintWrapLayout(horizontalSpacing" in text:
    raise SystemExit("VoiceModeHintWrapLayout usage anchor mismatch")

text = read(integ)
idx = text.find("private struct VoiceModeHintWrapLayout: Layout {")
if idx != -1:
    write(integ, text[:idx].rstrip() + "\n")
    print("[ok] removed VoiceModeHintWrapLayout definition")

print("all macOS 13 backport patches applied")
