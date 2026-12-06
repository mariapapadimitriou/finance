import XCTest

/// THL-311 (AI Phase 5, Pearl redesign canvas, Home page, Monthly review A):
/// Home's card (MR-01) → See your review → the page (MR-02) → Keep on its one
/// Worth a look question, answered in place (MR-04b) → Done → Home with the
/// card gone (MR-04c). Run by run_journeys.py
/// (`--suite PearlUITests/MonthReviewUITests testMonthReview`), whose server
/// runs on the 3rd of next month, so the demo's month is the review's. No
/// model is called: the page shows without Claude's line (MR-03b).
final class MonthReviewUITests: XCTestCase {
    private var app: XCUIApplication!
    private var stepNumber = 0

    private var shots: String { ProcessInfo.processInfo.environment["PEARL_SHOTS"] ?? NSTemporaryDirectory() }
    private var port: String { ProcessInfo.processInfo.environment["PEARL_PORT"] ?? "5051" }

    override func setUp() {
        continueAfterFailure = false
        app = XCUIApplication()
    }

    private func launch() {
        app.terminate()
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
    }

    private func step(_ name: String, settle: UInt32 = 1) {
        sleep(settle)
        stepNumber += 1
        let base = "\(shots)/testMonthReview-\(String(format: "%02d", stepNumber))-\(name.replacingOccurrences(of: " ", with: "-"))"
        FileManager.default.createFile(atPath: base + ".png", contents: XCUIScreen.main.screenshot().pngRepresentation)
        try? app.debugDescription.write(toFile: base + ".txt", atomically: true, encoding: .utf8)
        print("JOURNEY \(base).png")
    }

    private func element(_ text: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS[c] %@", text)).firstMatch
    }

    private func byID(_ id: String) -> XCUIElement {
        app.descendants(matching: .any).matching(identifier: id).firstMatch
    }

    private func tap(_ e: XCUIElement, _ what: String, timeout: TimeInterval = 20) {
        XCTAssertTrue(e.waitForExistence(timeout: timeout), "Couldn't find \(what)")
        var n = 0
        while !e.isHittable && n < 8 { app.swipeUp(velocity: .slow); n += 1 }
        if e.isHittable { e.tap() } else { e.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap() }
    }

    func testMonthReview() {
        launch()
        // MR-01: the card under the Allowance.
        let open = app.buttons["month-review-open"].firstMatch
        let found = open.waitForExistence(timeout: 30)
        if !found { step("no card") }
        XCTAssertTrue(found, "No review card on Home")
        XCTAssertTrue(element("in review").exists, "No \"<Month> in review\"")
        XCTAssertTrue(element("over").exists, "No \"$X left over\" or \"$X over\"")
        XCTAssertFalse(element("your Allowance").exists, "Still says \"over your Allowance\"")
        XCTAssertFalse(element("safe to spend").exists, "Says safe to spend")
        step("home card")
        // XCUITest calls the card's button not hittable on Home (the card is
        // on screen and its own taps work), so it's tapped where it is,
        // without scrolling first.
        open.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()

        // MR-02: the page.
        let figure = byID("month-review-figure").waitForExistence(timeout: 20)
        if !figure { step("no figure") }
        XCTAssertTrue(figure, "No figure")
        XCTAssertTrue(element("How your month went").exists, "No subtitle")
        XCTAssertTrue(element("Spent ").exists, "No Spent $X of $Y")
        XCTAssertTrue(byID("month-review-carry").exists, "No From last month")
        step("review page")

        // MR-04b: Keep, answered in place, with Undo on the toast.
        let keep = app.buttons["Keep"].firstMatch
        tap(keep, "Keep")
        XCTAssertTrue(byID("month-review-answered").waitForExistence(timeout: 15), "Not answered in place")
        XCTAssertTrue(element("kept").exists, "No \"kept\"")
        XCTAssertTrue(element("won’t ask about").waitForExistence(timeout: 5), "No toast")
        step("kept")

        // MR-04c: Done, back to Home, the card gone.
        tap(app.buttons["month-review-done"].firstMatch, "Done")
        XCTAssertTrue(app.buttons["profile-circle"].firstMatch.waitForExistence(timeout: 20), "Not back on Home")
        sleep(2)
        XCTAssertFalse(app.buttons["month-review-open"].firstMatch.exists, "The card is still on Home")
        step("home after done")

        // It stays gone after Home loads again.
        app.swipeDown(velocity: .fast)
        sleep(3)
        XCTAssertFalse(app.buttons["month-review-open"].firstMatch.exists, "The card came back")
    }
}
