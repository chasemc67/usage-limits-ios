import Foundation
import SwiftUI
import WidgetKit

@MainActor
final class AppModel: ObservableObject {
    @Published private(set) var snapshots: [ServiceKind: ServiceSnapshot]
    @Published private(set) var signedIn: [ServiceKind: Bool] = [:]
    @Published private(set) var refreshing: Set<ServiceKind> = []
    @Published var sheetKind: ServiceKind?
    /// Dismissed "use it or lose it" nudges: nudge key -> the reset date it applies to.
    @Published private(set) var dismissedNudges: [String: Date]

    private var lastRefresh: Date?

    init() {
        snapshots = SnapshotStore.loadAll()
        dismissedNudges = NudgeDismissals.load()
        reloadAuthState()
        #if DEBUG
        if Self.demoMode { seedDemo() }
        #endif
    }

    #if DEBUG
    /// Debug-only screenshot mode: launch with `-TMXDemo` to show sample data without signing in.
    static var demoMode: Bool { ProcessInfo.processInfo.arguments.contains("-TMXDemo") }

    private func seedDemo() {
        let now = Date()
        let d: Double = 86_400
        let s: [ServiceKind: ServiceSnapshot] = [
            .grokBot: ServiceSnapshot(kind: .grokBot, windows: [
                UsageWindow(id: "grok.weekly", label: "Shared weekly", usedPercent: 17, resetsAt: now.addingTimeInterval(3*d + 22*3600), windowSeconds: 604_800)],
                extras: ["Plan: Ultra"], fetchedAt: now, error: nil, unified: true),
            .codex: ServiceSnapshot(kind: .codex, windows: [
                UsageWindow(label: "Weekly", usedPercent: 70, resetsAt: now.addingTimeInterval(7*d), windowSeconds: 604_800)],
                extras: ["Plan: Plus", "Credits: 100", "Reset credits available: 2"], fetchedAt: now, error: nil),
            .claude: ServiceSnapshot(kind: .claude, windows: [
                UsageWindow(id: "claude.five_hour", label: "5-hour", usedPercent: 16, resetsAt: now.addingTimeInterval(42*60), windowSeconds: 18_000),
                UsageWindow(id: "claude.seven_day", label: "Weekly (all models)", usedPercent: 83, resetsAt: now.addingTimeInterval(3*d + 19*3600), windowSeconds: 604_800),
                UsageWindow(id: "claude.weekly_scoped.fable", label: "Weekly (Fable only)", usedPercent: 0, resetsAt: now.addingTimeInterval(5*d), windowSeconds: 604_800)],
                extras: ["Extra usage: off"], fetchedAt: now, error: nil),
            .cursor: ServiceSnapshot(kind: .cursor, windows: [
                UsageWindow(id: "cursor.shared", label: "Shared weekly", usedPercent: 17, resetsAt: now.addingTimeInterval(3*d + 22*3600), windowSeconds: 604_800)],
                extras: ["Plan: Ultra"], fetchedAt: now, error: nil, thirdPartyCents: 1234,
                thirdPartySince: Calendar.current.dateInterval(of: .month, for: now)?.start, unified: true),
            .antigravity: ServiceSnapshot(kind: .antigravity, windows: [
                UsageWindow(id: "antigravity.gemini.five_hour", label: "Gemini · 5-hour", usedPercent: 9.28, resetsAt: now.addingTimeInterval(2*3600 + 26*60), windowSeconds: 18_000, detail: "Gemini 4 Neon, Gemini 4 Carbon, Gemini 4 Argon, Gemini 4 Hydrogen"),
                UsageWindow(id: "antigravity.gemini.weekly", label: "Gemini · Weekly", usedPercent: 2.32, resetsAt: now.addingTimeInterval(6*d + 21*3600), windowSeconds: 604_800, detail: "Gemini 4 Neon, Gemini 4 Carbon, Gemini 4 Argon, Gemini 4 Hydrogen"),
                UsageWindow(id: "antigravity.claude_gpt.five_hour", label: "Claude & GPT · 5-hour", usedPercent: 0, resetsAt: nil, windowSeconds: 18_000, detail: "Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B"),
                UsageWindow(id: "antigravity.claude_gpt.weekly", label: "Claude & GPT · Weekly", usedPercent: 0, resetsAt: nil, windowSeconds: 604_800, detail: "Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B")],
                extras: [], fetchedAt: now, error: nil),
        ]
        SnapshotStore.saveAll(s)
        snapshots = s
        var st: [ServiceKind: Bool] = [:]
        for k in ServiceKind.allCases { st[k] = true }
        signedIn = st
    }
    #endif

    var lastUpdated: Date? {
        snapshots.values.map(\.fetchedAt).max()
    }

    var isRefreshingAny: Bool { !refreshing.isEmpty }

    var anySignedIn: Bool { signedIn.values.contains(true) }

    /// Cards and settings in display order (xAI replaces Cursor + Grok Bot on unified accounts).
    var sectionKinds: [ServiceKind] { UnifiedPlan.sectionKinds(snapshots) }

    func snapshot(_ kind: ServiceKind) -> ServiceSnapshot? {
        UnifiedPlan.sectionSnapshot(kind, in: snapshots)
    }

    /// xAI uses the shared Cursor credential.
    func isSignedIn(_ kind: ServiceKind) -> Bool { signedIn[kind.credentialGroup[0]] ?? false }

    func isRefreshing(_ kind: ServiceKind) -> Bool {
        kind.isDerived ? !refreshing.isDisjoint(with: kind.credentialGroup) : refreshing.contains(kind)
    }

    func reloadAuthState() {
        var state: [ServiceKind: Bool] = [:]
        for kind in ServiceKind.allCases {
            state[kind] = TokenStore.signedIn(kind)
        }
        signedIn = state
    }

    func refreshAll() async {
        await refresh(ServiceKind.allCases)
    }

    func refreshIfStale() async {
        if let lastRefresh, Date().timeIntervalSince(lastRefresh) < 120 { return }
        await refreshAll()
    }

    func refresh(_ kinds: [ServiceKind]) async {
        #if DEBUG
        if Self.demoMode { return }
        #endif
        reloadAuthState()
        let targets = kinds.filter { isSignedIn($0) && !refreshing.contains($0) }
        guard !targets.isEmpty else { return }

        refreshing.formUnion(targets)
        lastRefresh = Date()
        let result = await UsageService.fetchAll(targets)
        snapshots = result
        refreshing.subtract(targets)
        WidgetCenter.shared.reloadAllTimelines()
    }

    /// Called after any sign-in flow stores credentials.
    func didSignIn(_ kind: ServiceKind) {
        reloadAuthState()
        let group = kind.credentialGroup
        Task { await refresh(group) }
    }

    func isDismissed(_ nudge: UseItNudge) -> Bool {
        dismissedNudges[nudge.dismissalKey] != nil
    }

    /// Hides a nudge until its window resets; a new `resetsAt` produces a new key and re-shows it.
    func dismiss(_ nudge: UseItNudge) {
        var updated = dismissedNudges.filter { $0.value > Date() }
        updated[nudge.dismissalKey] = nudge.resetsAt
        dismissedNudges = updated
        NudgeDismissals.save(updated)
    }

    func signOut(_ kind: ServiceKind) {
        let group = kind.credentialGroup
        TokenStore.signOut(kind)
        SnapshotStore.remove(group)
        WebSessionCleaner.clear(for: kind)
        snapshots = SnapshotStore.loadAll()
        reloadAuthState()
        WidgetCenter.shared.reloadAllTimelines()
    }
}
