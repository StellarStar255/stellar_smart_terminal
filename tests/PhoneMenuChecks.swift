import XCTest
final class MenuTests: XCTestCase {
    @MainActor func testScroll() {
        let app = XCUIApplication()
        app.launch()
        let button = app.buttons["终端设置与断开连接"].firstMatch
        XCTAssertTrue(button.waitForExistence(timeout: 6))
        button.tap()
        sleep(1)
        let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.75, dy: 0.55))
        start.press(forDuration: 0.08, thenDragTo: app.coordinate(withNormalizedOffset: CGVector(dx: 0.75, dy: 0.09)), withVelocity: .fast, thenHoldForDuration: 0)
        usleep(600000)
        let end = app.descendants(matching: .any).matching(NSPredicate(format:"label == %@", "断开连接")).firstMatch
        var anchor: CGFloat?
        for _ in 0..<11 {
            guard end.exists else { XCTFail("bottom vanished"); return }
            let y = end.frame.midY
            print("menu bottom", y)
            if let anchor { XCTAssertEqual(y, anchor, accuracy: 3) } else { anchor = y }
            guard end.isHittable else { XCTFail("bottom at \(y)"); return }
            usleep(500000)
        }
    }
}
