import XCTest

final class AntigravityTests: XCTestCase {
    static func json(_ text: String) -> JSONValue {
        try! JSONValue.parse(Data(text.utf8))
    }

    static func date(_ iso: String) -> Date {
        ISO8601DateFormatter().date(from: iso)!
    }

    static let sampleFeedJSON = """
    {
      "version": 1,
      "fetchedAt": "2026-11-28T23:20:00Z",
      "groups": [
        {
          "id": "gemini",
          "name": "Gemini models",
          "models": ["Gemini 4 Neon", "Gemini 4 Carbon", "Gemini 4 Argon"],
          "windows": [
            {"id": "five_hour", "label": "5-hour", "remainingPercent": 90.72, "resetsAt": "2026-11-29T01:40:00Z"},
            {"id": "weekly", "label": "Weekly", "remainingPercent": 97.68, "resetsAt": "2026-12-05T20:30:00Z"}
          ]
        },
        {
          "id": "claude_gpt",
          "name": "Claude & GPT models",
          "models": ["Claude Opus 5.5", "Claude Sonnet 5.5", "GPT-OSS 120B"],
          "windows": [
            {"id": "five_hour", "label": "5-hour", "remainingPercent": 100, "resetsAt": null},
            {"id": "weekly", "label": "Weekly", "remainingPercent": 100, "resetsAt": null}
          ]
        }
      ]
    }
    """

    func testSampleFeedDecodesToWindowsWithNullResetsAt() throws {
        let now = Self.date("2026-11-28T23:30:00Z") // 10 minutes after fetchedAt
        let snapshot = try AntigravityFetcher.snapshot(from: Self.json(Self.sampleFeedJSON), now: now)

        XCTAssertEqual(snapshot.kind, .antigravity)
        XCTAssertNil(snapshot.error)
        XCTAssertTrue(snapshot.extras.isEmpty)
        XCTAssertEqual(snapshot.fetchedAt, Self.date("2026-11-28T23:20:00Z"))

        XCTAssertEqual(snapshot.windows.map(\.id), [
            "antigravity.gemini.five_hour",
            "antigravity.gemini.weekly",
            "antigravity.claude_gpt.five_hour",
            "antigravity.claude_gpt.weekly",
        ])
        XCTAssertEqual(snapshot.windows.map(\.label), [
            "Gemini · 5-hour",
            "Gemini · Weekly",
            "Claude & GPT · 5-hour",
            "Claude & GPT · Weekly",
        ])
        XCTAssertEqual(snapshot.windows.map(\.windowSeconds), [18_000, 604_800, 18_000, 604_800])

        XCTAssertEqual(snapshot.windows[0].usedPercent, 9.28, accuracy: 0.001)
        XCTAssertEqual(snapshot.windows[0].resetsAt, Self.date("2026-11-29T01:40:00Z"))
        XCTAssertEqual(snapshot.windows[0].detail, "Gemini 4 Neon, Gemini 4 Carbon, Gemini 4 Argon")

        XCTAssertEqual(snapshot.windows[1].usedPercent, 2.32, accuracy: 0.001)
        XCTAssertEqual(snapshot.windows[1].resetsAt, Self.date("2026-12-05T20:30:00Z"))

        XCTAssertEqual(snapshot.windows[2].usedPercent, 0, accuracy: 0.001)
        XCTAssertNil(snapshot.windows[2].resetsAt)
        XCTAssertEqual(snapshot.windows[2].detail, "Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B")

        XCTAssertEqual(snapshot.windows[3].usedPercent, 0, accuracy: 0.001)
        XCTAssertNil(snapshot.windows[3].resetsAt)
    }

    func testUsedPercentMathAndClamping() throws {
        let payload = Self.json("""
        {
          "version": 1,
          "fetchedAt": "2026-11-28T23:20:00Z",
          "groups": [
            {
              "id": "gemini",
              "name": "Gemini models",
              "models": [],
              "windows": [
                {"id": "five_hour", "label": "5-hour", "remainingPercent": 0, "resetsAt": "2026-11-29T01:00:00Z"},
                {"id": "weekly", "label": "Weekly", "remainingPercent": 33.33, "resetsAt": "2026-12-05T01:00:00Z"},
                {"id": "over", "label": "Over", "remainingPercent": -5, "resetsAt": null},
                {"id": "under", "label": "Under", "remainingPercent": 105, "resetsAt": null}
              ]
            }
          ]
        }
        """)
        let snapshot = try AntigravityFetcher.snapshot(from: payload, now: Self.date("2026-11-28T23:25:00Z"))
        XCTAssertEqual(snapshot.windows[0].usedPercent, 100, accuracy: 0.001)
        XCTAssertEqual(snapshot.windows[1].usedPercent, 66.67, accuracy: 0.001)
        XCTAssertEqual(snapshot.windows[2].usedPercent, 100, accuracy: 0.001)
        XCTAssertEqual(snapshot.windows[3].usedPercent, 0, accuracy: 0.001)
        XCTAssertNil(snapshot.windows[0].detail)
    }

    func testStaleFeedAddsExtrasAndKeepsWindowsWithoutError() throws {
        let fetched = Self.date("2026-11-28T23:20:00Z")
        // Exactly 45 minutes: not stale yet.
        let atThreshold = try AntigravityFetcher.snapshot(
            from: Self.json(Self.sampleFeedJSON),
            now: fetched.addingTimeInterval(45 * 60)
        )
        XCTAssertTrue(atThreshold.extras.isEmpty)
        XCTAssertNil(atThreshold.error)

        // 50 minutes: stale.
        let stale50m = try AntigravityFetcher.snapshot(
            from: Self.json(Self.sampleFeedJSON),
            now: fetched.addingTimeInterval(50 * 60)
        )
        XCTAssertNil(stale50m.error)
        XCTAssertEqual(stale50m.windows.count, 4)
        XCTAssertEqual(stale50m.extras, ["Feed updated 50m ago — is the Mac Mini online?"])

        // 2 hours: stale with hour formatting.
        let stale2h = try AntigravityFetcher.snapshot(
            from: Self.json(Self.sampleFeedJSON),
            now: fetched.addingTimeInterval(2 * 3600 + 120)
        )
        XCTAssertNil(stale2h.error)
        XCTAssertEqual(stale2h.extras, ["Feed updated 2h ago — is the Mac Mini online?"])
    }

    func testInvalidFeedThrowsServiceError() {
        XCTAssertThrowsError(try AntigravityFetcher.snapshot(from: Self.json("{}"))) { error in
            guard case ServiceError.invalidResponse = error else {
                XCTFail("Expected ServiceError.invalidResponse, got \(error)")
                return
            }
        }
        XCTAssertThrowsError(try AntigravityFetcher.snapshot(from: Self.json(#"{"version":1,"groups":[]}"#)))
    }

    func testCacheBustedURL() throws {
        let now = Date(timeIntervalSince1970: 1_795_908_000)
        let url = try XCTUnwrap(AntigravityFetcher.cacheBustedURL(from: AntigravityFetcher.defaultFeedURLString, now: now))
        XCTAssertEqual(url.absoluteString, "\(AntigravityFetcher.defaultFeedURLString)?t=1795908000")

        // Replaces an existing t param instead of duplicating it.
        let replaced = try XCTUnwrap(AntigravityFetcher.cacheBustedURL(from: "https://example.com/feed.json?foo=1&t=99", now: now))
        let items = URLComponents(url: replaced, resolvingAgainstBaseURL: false)?.queryItems ?? []
        XCTAssertEqual(items.filter { $0.name == "t" }.map(\.value), ["1795908000"])
        XCTAssertEqual(items.first(where: { $0.name == "foo" })?.value, "1")

        XCTAssertNil(AntigravityFetcher.cacheBustedURL(from: "not a url", now: now))
        XCTAssertNil(AntigravityFetcher.cacheBustedURL(from: "ftp://example.com/a.json", now: now))
    }

    func testServiceKindAndUseItNudgeIntegration() throws {
        XCTAssertTrue(ServiceKind.allCases.contains(.antigravity))
        XCTAssertTrue(UnifiedPlan.sectionKinds([:]).contains(.antigravity))

        let snapshot = try AntigravityFetcher.snapshot(
            from: Self.json(Self.sampleFeedJSON),
            now: Self.date("2026-11-28T23:25:00Z")
        )
        // 30 minutes before Gemini 5-hour resets (90.72% remaining >= 50% -> triggers nudge).
        // Claude & GPT windows have nil resetsAt -> ignored.
        let nudges = UseItNudge.nudges(
            snapshots: [.antigravity: snapshot],
            isSignedIn: { $0 == .antigravity },
            now: Self.date("2026-11-29T01:10:00Z")
        )
        XCTAssertEqual(nudges.count, 1)
        XCTAssertEqual(nudges.first?.kind, .antigravity)
        XCTAssertEqual(nudges.first?.window.id, "antigravity.gemini.five_hour")
    }
}
