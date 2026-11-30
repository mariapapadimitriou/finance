import XCTest

/// Profile › Trip check (product owner, 2026-11-29): the owner opens it (a
/// local ledger is the owner's own, as for AI usage), picks a range on the
/// Pearl date sheet, taps Check and sees the reason and the rows. Run by
/// run_journeys.py (`--suite PearlUITests/TripCheckUITests testTripCheck`)
/// on the demo ledger. No model is called.
final class TripCheckUITests: XCTestCase {
    private var app: XCUIApplication!
    private var stepNumber = 0

    private var shots: String { ProcessInfo.processInfo.environment["PEARL_SHOTS"] ?? NSTemporaryDirectory() }
    private var port: String { ProcessInfo.processInfo.environment["PEARL_PORT"] ?? "5051" }

    override func setUp() {
        continueAfterFailure = false
        app = XCUIApplication()
    }

    private func step(_ name: String, settle: UInt32 = 1) {
        sleep(settle)
        stepNumber += 1
        let base = "\(shots)/testTripCheck-\(String(format: "%02d", stepNumber))-\(name.replacingOccurrences(of: " ", with: "-"))"
        FileManager.default.createFile(atPath: base + ".png", contents: XCUIScreen.main.screenshot().pngRepresentation)
        try? app.debugDescription.write(toFile: base + ".txt", atomically: true, encoding: .utf8)
        print("JOURNEY \(base).png")
    }

    private func element(_ text: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS[c] %@", text)).firstMatch
    }

    private func tap(_ e: XCUIElement, _ what: String, timeout: TimeInterval = 15) {
        XCTAssertTrue(e.waitForExistence(timeout: timeout), "Couldn't find \(what)")
        var n = 0
        while !e.isHittable && n < 6 { app.swipeUp(velocity: .slow); n += 1 }
        if e.isHittable { e.tap() } else { e.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap() }
    }

    func testTripCheck() {
        app.launchArguments = ["-pearl.server", "http://localhost:\(port)", "-pearl.appearance", "light"]
        app.launch()
        let notNow = app.buttons["Not now"]
        if notNow.waitForExistence(timeout: 5) {
            sleep(1)
            notNow.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
        }
        XCTAssertTrue(app.tabBars.buttons["Home"].waitForExistence(timeout: 20), "No tab bar")
        // Whatever a stray tap opened on Home, back out of it.
        for _ in 0..<3 where !app.buttons["profile-circle"].firstMatch.waitForExistence(timeout: 3) {
            let back = app.buttons["Back"].firstMatch
            if back.exists { back.tap() } else { app.tabBars.buttons["Home"].tap() }
        }
        step("home")
        tap(app.buttons["profile-circle"].firstMatch, "the profile circle")
        tap(app.buttons["profile-trip-check"].firstMatch, "Trip check")
        XCTAssertTrue(element("Only you see this.").waitForExistence(timeout: 10), "No Trip check page")
        step("trip check empty")

        // From: a month back, on the Pearl date sheet (one tap on a day, Done).
        tap(app.buttons["trip-check-start"].firstMatch, "From")
        let prev = app.buttons.matching(NSPredicate(format: "label CONTAINS[c] 'previous month'")).firstMatch
        if prev.waitForExistence(timeout: 5) { prev.tap() }
        let day = app.buttons.matching(NSPredicate(format: "label ENDSWITH ' 10'")).firstMatch
        tap(day, "the 10th")
        tap(app.buttons["Done"].firstMatch, "Done")
        sleep(1)

        tap(app.buttons["trip-check-go"].firstMatch, "Check")
        XCTAssertTrue(app.otherElements["trip-check-reason"].waitForExistence(timeout: 20)
                      || element("Home:").waitForExistence(timeout: 5), "No reason")
        XCTAssertTrue(element("orig:").waitForExistence(timeout: 5), "No rows")
        step("trip check results")
    }
}
