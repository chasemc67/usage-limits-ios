import Foundation

struct AntigravityFetcher: ServiceFetcher {
    static let defaultFeedURLString =
        "https://raw.githubusercontent.com/chasemc67/usage-limits-ios/antigravity-data/antigravity.json"

    /// Feed age beyond which we keep the windows but warn that the Mac Mini collector may be offline.
    static let staleThreshold: TimeInterval = 45 * 60

    func fetch() async -> ServiceSnapshot {
        guard let rawURL = TokenStore.antigravityFeedURL else {
            return .failure(.antigravity, ServiceError.notSignedIn)
        }

        do {
            let now = Date()
            guard let url = Self.cacheBustedURL(from: rawURL, now: now) else {
                throw ServiceError.invalidResponse("invalid feed URL")
            }
            let result = try await HTTP.send(HTTP.request(url, headers: [
                "User-Agent": "UsageLimits-iOS/1.0",
            ]))
            guard result.isSuccess else { throw result.serviceError() }
            guard let json = result.json, json.object != nil else {
                throw ServiceError.invalidResponse("antigravity feed")
            }
            return try Self.snapshot(from: json, now: now)
        } catch {
            return .failure(.antigravity, error)
        }
    }

    /// Appends `?t=<unix>` (or replaces an existing `t` query item) to bypass CDN/raw caches.
    static func cacheBustedURL(from raw: String, now: Date = Date()) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard var components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              scheme == "https" || scheme == "http",
              let host = components.host, !host.isEmpty else {
            return nil
        }
        var items = (components.queryItems ?? []).filter { $0.name != "t" }
        items.append(URLQueryItem(name: "t", value: String(Int(now.timeIntervalSince1970))))
        components.queryItems = items
        return components.url
    }

    static func snapshot(from json: JSONValue, now: Date = Date()) throws -> ServiceSnapshot {
        guard let groups = json["groups"].array, !groups.isEmpty else {
            throw ServiceError.invalidResponse("missing quota groups")
        }

        var windows: [UsageWindow] = []
        for group in groups {
            guard group.object != nil else { continue }
            guard let groupID = group["id"].nonEmptyString else { continue }
            let groupName = shortGroupName(from: group["name"].nonEmptyString, fallbackID: groupID)
            let models = (group["models"].array ?? []).compactMap(\.nonEmptyString)
            let detail = models.isEmpty ? nil : models.joined(separator: ", ")

            guard let groupWindows = group["windows"].array else { continue }
            for entry in groupWindows {
                guard entry.object != nil,
                      let windowID = entry["id"].nonEmptyString,
                      let remaining = entry["remainingPercent"].double,
                      remaining.isFinite else { continue }

                let windowLabel = entry["label"].nonEmptyString ?? fallbackWindowLabel(for: windowID)
                let rawUsed = min(max(100 - remaining, 0), 100)
                let usedPercent = (rawUsed * 100).rounded() / 100
                let resetsAt = entry["resetsAt"].date
                let seconds = entry["windowSeconds"].int ?? windowSeconds(id: windowID, label: windowLabel)

                windows.append(UsageWindow(
                    id: "antigravity.\(groupID).\(windowID)",
                    label: "\(groupName) · \(windowLabel)",
                    usedPercent: usedPercent,
                    resetsAt: resetsAt,
                    windowSeconds: seconds,
                    detail: detail
                ))
            }
        }

        guard !windows.isEmpty else {
            throw ServiceError.invalidResponse("no quota windows reported")
        }

        let feedFetchedAt = json["fetchedAt"].date
        var extras: [String] = []
        if let feedFetchedAt, now.timeIntervalSince(feedFetchedAt) > Self.staleThreshold {
            extras.append("Feed updated \(Fmt.relative(feedFetchedAt, now: now)) — is the Mac Mini online?")
        }

        return ServiceSnapshot(
            kind: .antigravity,
            windows: windows,
            extras: extras,
            fetchedAt: feedFetchedAt ?? now,
            error: nil
        )
    }

    /// "Gemini models" -> "Gemini", "Claude & GPT models" -> "Claude & GPT".
    static func shortGroupName(from name: String?, fallbackID: String) -> String {
        if let name {
            var trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.lowercased().hasSuffix(" models") {
                trimmed = String(trimmed.dropLast(" models".count)).trimmingCharacters(in: .whitespacesAndNewlines)
            }
            if !trimmed.isEmpty { return trimmed }
        }
        switch fallbackID.lowercased() {
        case "gemini": return "Gemini"
        case "claude_gpt": return "Claude & GPT"
        default:
            return fallbackID
                .split(separator: "_")
                .map { $0.prefix(1).uppercased() + $0.dropFirst() }
                .joined(separator: " ")
        }
    }

    private static func fallbackWindowLabel(for windowID: String) -> String {
        switch windowID.lowercased() {
        case "five_hour", "5h": return "5-hour"
        case "weekly", "seven_day": return "Weekly"
        default: return windowID
        }
    }

    private static func windowSeconds(id: String, label: String) -> Int? {
        let lowerID = id.lowercased()
        let lowerLabel = label.lowercased()
        if lowerID == "five_hour" || lowerID == "5h" || lowerLabel.contains("5-hour") || lowerLabel.contains("5 hour") {
            return 18_000
        }
        if lowerID == "weekly" || lowerID == "seven_day" || lowerLabel.contains("week") || lowerLabel.contains("7-day") {
            return 604_800
        }
        return nil
    }
}
