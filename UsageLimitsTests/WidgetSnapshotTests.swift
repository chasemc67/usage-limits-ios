import SwiftUI
import UIKit
import XCTest

/// Renders widgets to PNGs so the layouts can be checked at real sizes.
@MainActor
final class WidgetSnapshotTests: XCTestCase {
    func testMediumUnifiedSnapshot() throws {
        try render(MediumWidgetView(entry: UsageEntry.sample(provider: .claude, unified: true)),
                   size: CGSize(width: 338, height: 158),
                   named: "medium-unified.png")
    }

    func testMediumClassicSnapshot() throws {
        try render(MediumWidgetView(entry: UsageEntry.sample(provider: .claude)),
                   size: CGSize(width: 338, height: 158),
                   named: "medium-classic.png")
    }

    func testSmallAntigravitySnapshot() throws {
        try render(SmallWidgetView(entry: UsageEntry.sample(provider: .antigravity)),
                   size: CGSize(width: 158, height: 158),
                   named: "small-antigravity.png")
    }

    func testLargeUnifiedSnapshot() throws {
        try render(LargeWidgetView(entry: UsageEntry.sample(provider: .claude, unified: true)),
                   size: CGSize(width: 338, height: 354),
                   named: "large-unified.png")
    }

    func testLargeClassicSnapshot() throws {
        try render(LargeWidgetView(entry: UsageEntry.sample(provider: .claude)),
                   size: CGSize(width: 338, height: 354),
                   named: "large-classic.png")
    }

    private func render<V: View>(_ content: V, size: CGSize, named name: String) throws {
        let view = content
            .padding(16)
            .frame(width: size.width, height: size.height)
            .background(TerminalBackground())
            .clipShape(RoundedRectangle(cornerRadius: 22))
            .environment(\.colorScheme, .dark)
            .environment(\.widgetRenderingMode, .fullColor)

        let renderer = ImageRenderer(content: view)
        renderer.scale = 3
        renderer.proposedSize = ProposedViewSize(width: size.width, height: size.height)
        let data = try XCTUnwrap(renderer.uiImage?.pngData(), "ImageRenderer produced no PNG for \(name)")

        let directory = ProcessInfo.processInfo.environment["TMX_SHOT_DIR"] ?? NSTemporaryDirectory()
        try FileManager.default.createDirectory(atPath: directory, withIntermediateDirectories: true)
        let url = URL(fileURLWithPath: directory, isDirectory: true).appendingPathComponent(name)
        try data.write(to: url)
        XCTAssertGreaterThan(data.count, 1_000, url.path)
    }
}
