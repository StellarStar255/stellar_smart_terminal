import XCTest

@MainActor
final class MenuTests: XCTestCase {
    private func launch(_ arguments: [String] = []) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments += arguments
        app.launch()
        XCTAssertTrue(app.buttons["终端设置与断开连接"].firstMatch.waitForExistence(timeout: 8))
        return app
    }

    private func item(_ label: String, in app: XCUIApplication) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", label)).firstMatch
    }

    private func scroll(_ app: XCUIApplication) {
        usleep(450000)
        let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.75, dy: 0.50))
        let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.75, dy: 0.08))
        start.press(forDuration: 0.08, thenDragTo: end, withVelocity: .fast, thenHoldForDuration: 0)
        usleep(600000)
    }

    private func stable(_ end: XCUIElement, samples: Int = 11) {
        var anchor: CGFloat?
        for _ in 0..<samples {
            guard end.exists && end.isHittable else { XCTFail("Menu item moved off screen"); return }
            let y = end.frame.midY
            if let anchor { XCTAssertEqual(y, anchor, accuracy: 3) } else { anchor = y }
            usleep(500000)
        }
    }

    func testBackgroundPreview() {
        for (expected, next) in [("正常显示", "模糊显示"), ("模糊显示", "完全隐藏"), ("完全隐藏", "正常显示")] {
            let app = launch()
            app.buttons["终端设置与断开连接"].firstMatch.tap()
            scroll(app)
            let menu = app.descendants(matching: .any)
                .matching(NSPredicate(format: "label BEGINSWITH %@", "后台预览")).firstMatch
            XCTAssertTrue(menu.waitForExistence(timeout: 3))
            menu.tap()
            let selected = item(expected, in: app)
            XCTAssertTrue(selected.waitForExistence(timeout: 3))
            XCTAssertTrue(selected.isSelected)
            item(next, in: app).tap()
            usleep(650000)
            app.terminate()
        }
    }

    func testScrollAndRepeatSize() {
        let app = launch()
        app.buttons["终端设置与断开连接"].firstMatch.tap()
        XCTAssertTrue(item("连接诊断", in: app).isHittable)
        scroll(app)
        stable(item("断开连接", in: app))
        for (label, size) in [("放大字号", 15), ("放大字号", 16), ("缩小字号", 15), ("重置字号", 14)] {
            let control = item(label, in: app)
            guard control.exists && control.isHittable else { XCTFail(label); return }
            control.tap()
            XCTAssertEqual(app.buttons["终端设置与断开连接"].firstMatch.value as? String, "font-\(size)")
        }
        XCTAssertTrue(item("断开连接", in: app).isHittable)
    }

    func testPaneSignals() {
        let app = launch(["-PaneSignals"])
        let badge = app.buttons["有新提醒"].firstMatch
        XCTAssertTrue(badge.waitForExistence(timeout: 4))
        XCTAssertEqual(badge.value as? String, "2 个终端等待操作")
        badge.tap()
        let names = ["Bells", "Drums", "Horn", "Flute", "Violin"]
        var y: CGFloat = -1
        for name in names {
            let row = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", name)).firstMatch
            XCTAssertTrue(row.waitForExistence(timeout: 3))
            XCTAssertGreaterThan(row.frame.midY, y)
            y = row.frame.midY
        }
        app.coordinate(withNormalizedOffset: CGVector(dx: 0.04, dy: 0.65)).tap()
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        for (name, state) in [("Bells", "等待操作"), ("Horn", "命令失败"), ("Flute", "命令已完成"), ("Violin", "正在输出")] {
            let row = app.buttons.matching(NSPredicate(format: "label CONTAINS %@ AND label CONTAINS %@", name, state))
            XCTAssertTrue(row.firstMatch.waitForExistence(timeout: 3))
        }
    }

    func testReminders() {
        let app = launch()
        app.buttons["提醒"].firstMatch.tap()
        scroll(app)
        let oldest = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "输出停顿")).firstMatch
        for _ in 0..<4 {
            if oldest.exists && oldest.isHittable { break }
            scroll(app)
        }
        stable(oldest)
        app.coordinate(withNormalizedOffset: CGVector(dx: 0.05, dy: 0.5)).tap()
        app.buttons["有新提醒"].firstMatch.tap()
        XCTAssertTrue(app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "终端触发了提醒规则"))
            .firstMatch.waitForExistence(timeout: 3))
    }

    func testRecovery() {
        for edited in [false, true] {
            let app = launch(edited ? ["-Recovery", "-EditDuringRecovery"] : ["-Recovery"])
            app.buttons["终端设置与断开连接"].firstMatch.tap()
            let restore = item("恢复上次未确认的文字", in: app)
            if !restore.isHittable { scroll(app) }
            restore.tap()
            let confirm = app.buttons["替换当前草稿"].firstMatch
            XCTAssertTrue(confirm.waitForExistence(timeout: 3))
            usleep(400000)
            confirm.tap()
            if edited {
                XCTAssertTrue(item("草稿或待恢复文字已变化，未替换草稿", in: app).waitForExistence(timeout: 2))
                app.buttons["更多输入方式"].firstMatch.tap()
                item("编辑多行文字", in: app).tap()
            }
            let expected = edited ? "Updated score" : "Previous score"
            XCTAssertTrue(app.descendants(matching: .any).matching(NSPredicate(format: "value == %@", expected))
                .firstMatch.waitForExistence(timeout: 4))
        }
    }

    func testShortReaderWheel() {
        let app = launch(["-ShortReader"])
        let output = app.textViews.firstMatch
        let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.34))
        let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.59))
        XCTAssertTrue(output.waitForExistence(timeout: 5))
        XCTAssertEqual(output.value as? String, "Latest orchard")
        start.press(forDuration: 0.08, thenDragTo: end)
        XCTAssertEqual(output.value as? String, "Earlier orchard")
        end.press(forDuration: 0.08, thenDragTo: start)
        XCTAssertEqual(output.value as? String, "Latest orchard")
    }

    func testReaderTopEdge() throws {
        let app = launch(["-EdgeReader"])
        let output = app.descendants(matching: .textView)
            .matching(NSPredicate(format: "identifier BEGINSWITH %@", "peakY_")).firstMatch
        XCTAssertTrue(output.waitForExistence(timeout: 5))
        let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.27))
        let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.68))
        for _ in 0..<3 {
            start.press(forDuration: 0.08, thenDragTo: end, withVelocity: .slow, thenHoldForDuration: 0.2)
        }
        let peak = try XCTUnwrap(Int(output.identifier.dropFirst("peakY_".count)))
        print("Peak reader origin", peak)
        XCTAssertGreaterThanOrEqual(peak, -1)
        XCTAssertLessThanOrEqual(peak, 1)
    }

    func testScrollReader() throws {
        let app = launch(["-ScrollReader"])
        let output = app.descendants(matching: .textView)
            .matching(NSPredicate(format: "identifier BEGINSWITH %@", "readerY_")).firstMatch
        XCTAssertTrue(output.waitForExistence(timeout: 5))
        func origin() throws -> Int {
            try XCTUnwrap(Int(output.identifier.dropFirst("readerY_".count)))
        }
        let live = app.buttons["回到底部"].firstMatch
        XCTAssertFalse(live.exists)
        let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.35))
        let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.62))
        for _ in 0..<2 {
            let before = try origin()
            start.press(forDuration: 0.08, thenDragTo: end, withVelocity: .slow, thenHoldForDuration: 0.2)
            XCTAssertTrue(live.waitForExistence(timeout: 3))
            XCTAssertGreaterThan(try origin(), before + 30)
        }
        live.tap()
        XCTAssertTrue(live.waitForNonExistence(timeout: 3))
    }

    func testWideReader() {
        let app = launch(["-WideReader"])
        let blocks = app.scrollViews.matching(identifier: "terminal.horizontal")
        XCTAssertTrue(blocks.element(boundBy: 1).waitForExistence(timeout: 5))
        XCTAssertEqual(blocks.count, 2)
        for index in 0..<2 {
            let block = blocks.element(boundBy: index)
            block.swipeLeft()
            XCTAssertEqual(block.value as? String, "panned")
            XCTAssertEqual(blocks.element(boundBy: 1 - index).value as? String, "leading")
            block.swipeRight()
            XCTAssertEqual(block.value as? String, "leading")
        }
    }

    func testReleasedInput() {
        let app = launch(["-TakeInput"])
        let key = app.buttons["向左"].firstMatch
        XCTAssertTrue(key.waitForExistence(timeout: 5))
        XCTAssertTrue(key.isEnabled)
        XCTAssertFalse(app.buttons["接管输入"].firstMatch.exists)
        XCTAssertFalse(app.alerts.firstMatch.exists)
    }

    func testInput() {
        let app = launch()
        app.buttons["更多输入方式"].firstMatch.tap()
        stable(item("编辑多行文字", in: app))
    }

    func testRotateAndLargeType() {
        let app = launch(["-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryXXXL"])
        defer { XCUIDevice.shared.orientation = .portrait }
        for orientation in [UIDeviceOrientation.landscapeLeft, .portrait] {
            let settings = app.buttons["终端设置与断开连接"].firstMatch
            XCUIDevice.shared.orientation = orientation
            // XCTest can report the new orientation while the button still
            // has a rotated, off-screen frame. Tap only once it has settled.
            let deadline = ContinuousClock.now.advanced(by: .seconds(5))
            var settled = false
            repeat {
                let bounds = app.frame
                let button = settings.frame
                usleep(120000)
                if (bounds.width > bounds.height) == orientation.isLandscape,
                   bounds.contains(button), !button.isEmpty, settings.frame == button, settings.isHittable {
                    settled = true
                    break
                }
            } while ContinuousClock.now < deadline
            let latency = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "往返延迟")).firstMatch
            XCTAssertTrue(latency.waitForExistence(timeout: 10) && latency.isHittable)
            guard settled else {
                XCTFail("Settings button not reachable after rotation")
                return
            }
            settings.tap()
            let diagnostics = item("连接诊断", in: app)
            // A menu item can enter the accessibility tree during the
            // rotation animation, before its hit target is ready.
            let ready = NSPredicate(format: "exists == true AND hittable == true")
            let visible = XCTNSPredicateExpectation(predicate: ready, object: diagnostics)
            XCTAssertEqual(XCTWaiter.wait(for: [visible], timeout: 4), .completed)
            let end = item("断开连接", in: app)
            for _ in 0..<4 {
                if end.exists && end.isHittable { break }
                scroll(app)
            }
            stable(end, samples: 4)
            app.coordinate(withNormalizedOffset: CGVector(dx: 0.04, dy: 0.4)).tap()
        }
    }

    func testKeyboardInterruption() {
        let app = launch(["-InterruptKeyboard"])
        let open = app.buttons["打开键盘"].firstMatch
        let close = app.buttons["收起键盘"].firstMatch
        let baseline = open.frame.midY
        open.tap()
        XCTAssertTrue(open.waitForExistence(timeout: 6))
        usleep(500000)
        XCTAssertEqual(open.frame.midY, baseline, accuracy: 4)
        usleep(5000000)
        open.tap()
        XCTAssertTrue(close.waitForExistence(timeout: 4))
        usleep(450000)
        XCTAssertLessThan(close.frame.midY, baseline - 100)
        close.tap()
        XCTAssertTrue(open.waitForExistence(timeout: 4))
        usleep(400000)
        XCTAssertEqual(open.frame.midY, baseline, accuracy: 4)
    }

    func testCursorKeys() {
        let app = launch(["-CursorKeys"])
        let keys = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "Keys")).firstMatch
        let left = app.buttons["向左"].firstMatch
        let right = app.buttons["向右"].firstMatch
        XCTAssertTrue(left.waitForExistence(timeout: 3))
        left.tap()
        XCTAssertEqual(keys.label, "Keys l")
        right.press(forDuration: 0.86)
        let held = keys.label
        XCTAssertTrue(held.hasPrefix("Keys lrrr"), held)
        usleep(250000)
        XCTAssertEqual(keys.label, held)
        let start = app.buttons["向上"].firstMatch.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
        start.press(forDuration: 0.06, thenDragTo: start.withOffset(CGVector(dx: 78, dy: 0)))
        let swipe = keys.label
        XCTAssertTrue(swipe.count > held.count && swipe.dropFirst(held.count).allSatisfy { $0 == "r" }, swipe)
        app.buttons["退格"].firstMatch.press(forDuration: 0.83)
        let deleted = keys.label
        XCTAssertTrue(deleted.hasPrefix(swipe + "bb"), deleted)
        usleep(250000)
        XCTAssertEqual(keys.label, deleted)
    }

    func testPromptTap() {
        let app = launch(["-CursorKeys"])
        let output = app.descendants(matching: .any)["terminal.output"].firstMatch
        let keys = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "Keys")).firstMatch
        app.buttons["打开键盘"].firstMatch.tap()
        XCTAssertTrue(app.buttons["收起键盘"].firstMatch.waitForExistence(timeout: 4))
        let origin = output.coordinate(withNormalizedOffset: .zero)
        origin.withOffset(CGVector(dx: 45, dy: 8)).tap()
        let moved = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "Keys ll")).firstMatch
        XCTAssertTrue(moved.waitForExistence(timeout: 3), keys.label)
        let after = keys.label
        origin.withOffset(CGVector(dx: 200, dy: 8)).tap()
        usleep(500000)
        XCTAssertEqual(keys.label, after)
    }

    func testAutomaticConversation() {
        let app = launch(["-ChatDefaults"])
        XCTAssertTrue(app.buttons["打开对话输入"].firstMatch.waitForExistence(timeout: 4))
        app.descendants(matching: .any)["terminal.output"].firstMatch.tap()
        XCTAssertTrue(app.descendants(matching: .any)["draft.inline"].firstMatch.waitForExistence(timeout: 4))
        app.buttons["收起"].firstMatch.tap()
        app.buttons["更多输入方式"].firstMatch.tap()
        item("切回实时输入", in: app).tap()
        XCTAssertTrue(app.buttons["打开键盘"].firstMatch.waitForExistence(timeout: 3))
    }

    func testConversationInput() {
        let app = launch(["-CursorKeys"])
        let more = app.buttons["更多输入方式"].firstMatch
        more.tap()
        item("对话输入", in: app).tap()
        let draft = app.descendants(matching: .any)["draft.inline"].firstMatch
        XCTAssertTrue(draft.waitForExistence(timeout: 4))
        draft.typeText("spring garden")
        XCTAssertEqual(draft.value as? String, "spring garden")
        app.buttons["收起"].firstMatch.tap()
        let chat = app.buttons["打开对话输入"].firstMatch
        XCTAssertTrue(chat.waitForExistence(timeout: 3))
        chat.tap()
        XCTAssertTrue(draft.waitForExistence(timeout: 3))
        XCTAssertEqual(draft.value as? String, "spring garden")
        app.buttons["收起"].firstMatch.tap()
        app.descendants(matching: .any)["terminal.output"].firstMatch.tap()
        XCTAssertTrue(draft.waitForExistence(timeout: 3))
        app.buttons["收起"].firstMatch.tap()
        more.tap()
        item("切回实时输入", in: app).tap()
        XCTAssertTrue(app.buttons["打开键盘"].firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(app.buttons["继续编辑草稿"].firstMatch.exists)
    }

    func testKeyboardDraft() {
        let app = launch(["-CursorKeys"])
        app.buttons["打开键盘"].firstMatch.press(forDuration: 0.8)
        item("编辑多行文字", in: app).tap()
        let draft = app.descendants(matching: .any)["draft.inline"].firstMatch
        XCTAssertTrue(draft.waitForExistence(timeout: 3))
        draft.tap()
        draft.typeText("garden")
        app.buttons["全屏编辑"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["编辑草稿"].waitForExistence(timeout: 3))
        app.buttons["完成"].firstMatch.tap()
        XCTAssertTrue(draft.waitForExistence(timeout: 3))
        XCTAssertEqual(draft.value as? String, "garden")
        app.buttons["收起"].firstMatch.tap()
        XCTAssertTrue(app.buttons["继续编辑草稿"].firstMatch.waitForExistence(timeout: 3))
    }

    func testKeyboardAndHand() {
        let app = launch()
        app.buttons["打开键盘"].firstMatch.tap()
        XCTAssertTrue(app.buttons["收起键盘"].firstMatch.waitForExistence(timeout: 4))
        app.buttons["收起键盘"].firstMatch.tap()
        app.buttons["终端设置与断开连接"].firstMatch.tap()
        scroll(app)
        item("单手操作", in: app).tap()
        XCTAssertTrue(item("左手", in: app).waitForExistence(timeout: 3))
        item("右手", in: app).tap()
        XCTAssertTrue(app.buttons["终端设置与断开连接"].firstMatch.isHittable)
    }

    func testLongStayAndRepeatedOpen() {
        let app = launch(["-MenuChurn"])
        let settings = app.buttons["终端设置与断开连接"].firstMatch
        for cycle in 0..<6 {
            settings.tap()
            scroll(app)
            stable(item("断开连接", in: app), samples: cycle == 0 ? 100 : 4)
            app.coordinate(withNormalizedOffset: CGVector(dx: 0.04, dy: 0.5)).tap()
        }
    }

    func testTransitions() {
        let app = launch(["-MenuTransitions"])
        app.buttons["终端设置与断开连接"].firstMatch.tap()
        scroll(app)
        stable(item("断开连接", in: app), samples: 16)
    }

    func testStaleSettings() {
        for (argument, message) in [
            ("-MenuReplace", "连接或终端已变化，请重新打开菜单"),
            ("-MenuRevoke", "操作状态或权限已变化，请重新打开菜单")
        ] {
            let app = launch([argument])
            let settings = app.buttons["终端设置与断开连接"].firstMatch
            settings.tap()
            let history = item("回滚历史与跳转", in: app)
            stable(history, samples: 3)
            history.tap()
            XCTAssertTrue(app.staticTexts[message].firstMatch.waitForExistence(timeout: 2))
            XCTAssertFalse(app.buttons["跳转"].firstMatch.exists)
            if argument == "-MenuRevoke" {
                settings.tap()
                XCTAssertTrue(item("连接诊断", in: app).waitForExistence(timeout: 2))
                XCTAssertFalse(history.exists)
            }
        }
    }

    func testHistoryMenu() {
        let app = launch()
        app.buttons["终端设置与断开连接"].firstMatch.tap()
        item("回滚历史与跳转", in: app).tap()
        app.buttons["跳转"].firstMatch.tap()
        let recent = item("最近命令", in: app)
        stable(recent, samples: 6)
        recent.tap()
        XCTAssertTrue(app.staticTexts["按电脑端命令标记定位"].firstMatch.waitForExistence(timeout: 3))
        app.buttons["命令"].firstMatch.tap()
        stable(item("分段阅读", in: app), samples: 4)
    }

    func testDesktopPresets() {
        let pad = UIDevice.current.userInterfaceIdiom == .pad
        if pad { XCUIDevice.shared.orientation = .landscapeLeft }
        defer { if pad { XCUIDevice.shared.orientation = .portrait } }
        let app = launch(["-Presets"])
        app.buttons[pad ? "sidebar.presets" : "terminal.presets"].firstMatch.tap()
        XCTAssertTrue(app.staticTexts["Warmup"].firstMatch.waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["Tempo"].firstMatch.exists)
        XCTAssertTrue(app.staticTexts["echo tune\necho play"].firstMatch.exists)
        app.buttons["执行"].firstMatch.tap()
        XCTAssertTrue(app.buttons["确认执行"].firstMatch.waitForExistence(timeout: 3))
        app.buttons["取消"].firstMatch.tap()
        app.buttons["填入编辑框"].firstMatch.tap()
        XCTAssertTrue(app.buttons["替换"].firstMatch.waitForExistence(timeout: 3))
        app.buttons["取消"].firstMatch.tap()
        let search = app.searchFields["搜索名称或命令内容"].firstMatch
        XCTAssertTrue(search.waitForExistence(timeout: 3))
        search.tap()
        search.typeText("tempo")
        XCTAssertTrue(app.staticTexts["Warmup"].firstMatch.waitForNonExistence(timeout: 3))
        XCTAssertTrue(app.staticTexts["Tempo"].firstMatch.exists)
    }

    func testLocalCommandsWithOlderHost() {
        let app = launch(["-LocalCommands"])
        app.buttons["更多输入方式"].firstMatch.tap()
        app.buttons.matching(NSPredicate(format: "label == %@ AND identifier != %@", "快捷命令", "terminal.presets")).firstMatch.tap()
        XCTAssertTrue(app.staticTexts["Practice"].firstMatch.waitForExistence(timeout: 4))
        XCTAssertTrue(app.buttons["新建命令"].firstMatch.exists)
        XCTAssertFalse(app.buttons["执行"].firstMatch.exists)
        app.buttons["填入编辑框"].firstMatch.tap()
        let draft = app.descendants(matching: .any)["draft.inline"].firstMatch
        XCTAssertTrue(draft.waitForExistence(timeout: 4))
        XCTAssertEqual(draft.value as? String, "echo chime")
    }

    func testConversationPresets() {
        let app = launch(["-Presets", "-Conversation"])
        app.buttons["terminal.presets"].firstMatch.tap()
        let run = app.buttons["执行"].firstMatch
        XCTAssertTrue(run.waitForExistence(timeout: 3))
        XCTAssertFalse(run.isEnabled)
        XCTAssertTrue(app.buttons["填入编辑框"].firstMatch.isEnabled)
    }

    func testPadSidebar() throws {
        try XCTSkipUnless(UIDevice.current.userInterfaceIdiom == .pad)
        XCUIDevice.shared.orientation = .landscapeLeft
        defer { XCUIDevice.shared.orientation = .portrait }
        let app = launch(["-ProjectPicker", "-WindowLayout", "-WindowCard", "-PadSidebar", "-phone.grouping", "window"])
        let heading = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Concert,")).firstMatch
        let shell = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Shell #2")).firstMatch
        let toggle = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "侧栏")).firstMatch
        XCTAssertTrue(shell.waitForExistence(timeout: 5))
        XCTAssertTrue(shell.label.contains("新输出"))
        XCTAssertLessThan(shell.frame.maxX, 270)
        XCTAssertFalse(app.buttons["完成"].exists)
        XCTAssertTrue(app.searchFields.firstMatch.exists)
        XCTAssertLessThan(app.buttons["Esc"].firstMatch.frame.width, 90)
        heading.tap()
        XCTAssertTrue(shell.waitForNonExistence(timeout: 3))
        XCTAssertTrue(heading.label.contains("新输出"))
        heading.tap()
        shell.tap()
        XCTAssertTrue(shell.isSelected)
        XCTAssertTrue(toggle.label.contains("Shell #2"))
        toggle.tap()
        XCTAssertTrue(shell.waitForNonExistence(timeout: 3))
        toggle.tap()
        XCTAssertTrue(shell.waitForExistence(timeout: 3))
        XCUIDevice.shared.orientation = .portrait
        XCTAssertTrue(shell.waitForNonExistence(timeout: 4))
        toggle.tap()
        XCTAssertTrue(shell.waitForExistence(timeout: 3))
        app.buttons["在此窗口新建终端"].firstMatch.tap()
        XCTAssertTrue(app.buttons["启动 Codex"].firstMatch.waitForExistence(timeout: 3))
    }

    func testPadSearchAndActions() throws {
        try XCTSkipUnless(UIDevice.current.userInterfaceIdiom == .pad)
        XCUIDevice.shared.orientation = .landscapeLeft
        defer { XCUIDevice.shared.orientation = .portrait }
        let app = launch(["-ProjectPicker", "-WindowLayout", "-PadSidebar", "-phone.grouping", "window"])
        let search = app.searchFields.firstMatch
        XCTAssertTrue(search.waitForExistence(timeout: 4))
        search.tap()
        search.typeText("Orchard")
        let orchard = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Orchard")).firstMatch
        XCTAssertTrue(orchard.waitForExistence(timeout: 3))
        XCTAssertFalse(app.buttons["在此窗口新建终端"].firstMatch.exists)
        orchard.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 3))
        XCTAssertTrue(orchard.isSelected)
        XCTAssertTrue(app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Orchard · Atlas")).firstMatch.exists)
        app.buttons["更多操作"].firstMatch.tap()
        XCTAssertTrue(item("收藏置顶", in: app).waitForExistence(timeout: 3))
    }

    func testPadProjectPicker() throws {
        try XCTSkipUnless(UIDevice.current.userInterfaceIdiom == .pad)
        XCUIDevice.shared.orientation = .landscapeLeft
        defer { XCUIDevice.shared.orientation = .portrait }
        let app = launch(["-ProjectPicker", "-CodexProfiles", "-LastCodex"])
        let add = app.buttons["pane.newTerminal"].firstMatch
        XCTAssertTrue(add.waitForExistence(timeout: 4))
        add.tap()
        let project = app.buttons["launch.project.studio"].firstMatch
        XCTAssertTrue(project.waitForExistence(timeout: 4))
        project.tap()
        XCTAssertTrue(app.buttons["启动 Codex"].firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(app.buttons["新建终端"].firstMatch.exists)
        app.buttons["启动 Codex"].firstMatch.tap()
        let full = app.buttons["代理 8123 · 完全访问"].firstMatch
        XCTAssertTrue(full.waitForExistence(timeout: 4))
        XCTAssertTrue(full.isSelected)
        app.buttons["启动 Codex"].firstMatch.tap()
        XCTAssertTrue(app.alerts.buttons["确认启动"].firstMatch.waitForExistence(timeout: 3))
        app.alerts.buttons["取消"].firstMatch.tap()
        XCTAssertTrue(full.isSelected)
    }

    func testNarrowPad() throws {
        try XCTSkipUnless(UIDevice.current.userInterfaceIdiom == .pad)
        let app = launch(["-NarrowPad", "-WindowLayout", "-phone.grouping", "window"])
        XCTAssertFalse(app.searchFields.firstMatch.exists)
        let title = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Garden")).firstMatch
        XCTAssertFalse(title.label.contains("proxy"))
        title.tap()
        XCTAssertTrue(app.buttons["完成"].firstMatch.waitForExistence(timeout: 4))
    }

    func testWindowCard() {
        let app = launch(["-ProjectPicker", "-WindowLayout", "-WindowCard", "-phone.grouping", "window"])
        app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Concert")).firstMatch.tap()
        let heading = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Concert,")).firstMatch
        let shell = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Shell #2")).firstMatch
        XCTAssertTrue(shell.waitForExistence(timeout: 3))
        XCTAssertTrue(shell.label.contains("新输出"))
        XCTAssertTrue(app.buttons["Shell #1"].firstMatch.exists)
        XCTAssertTrue(app.buttons["Atlas"].firstMatch.exists)
        heading.tap()
        XCTAssertTrue(shell.waitForNonExistence(timeout: 3))
        XCTAssertTrue(heading.label.contains("新输出"))
        XCTAssertGreaterThanOrEqual(heading.frame.height, 44)
        let orchard = app.cells.containing(NSPredicate(format: "label BEGINSWITH %@", "Orchard")).firstMatch
        let concert = app.cells.containing(NSPredicate(format: "label BEGINSWITH %@", "Concert,")).firstMatch
        XCTAssertEqual(orchard.frame.maxY, concert.frame.minY, accuracy: 2)
        heading.tap()
        XCTAssertTrue(shell.waitForExistence(timeout: 3))
        app.buttons["在此窗口新建终端"].firstMatch.tap()
        XCTAssertTrue(app.buttons["启动 Codex"].firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(app.staticTexts["3. Concert"].firstMatch.exists)
    }

    func testWindowLayout() {
        let app = launch(["-ProjectPicker", "-WindowLayout", "-phone.grouping", "window"])
        app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Garden")).firstMatch.tap()
        let orchard = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@ AND label CONTAINS %@", "Orchard", "Atlas")).firstMatch
        XCTAssertTrue(orchard.waitForExistence(timeout: 3))
        XCTAssertTrue(orchard.label.contains("新输出"))
        XCTAssertFalse(orchard.label.contains("#"))
        XCTAssertTrue(orchard.label.contains("代理 8123"))
        XCTAssertTrue(app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Atlas #2")).firstMatch.exists)
        XCTAssertEqual(app.buttons.matching(identifier: "在此窗口新建终端").count, 1)
        app.buttons["更多操作"].firstMatch.tap()
        let add = app.buttons["在此窗口新建终端"].firstMatch
        XCTAssertTrue(add.waitForExistence(timeout: 3))
        add.tap()
        XCTAssertTrue(app.buttons["启动 Codex"].firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(app.staticTexts["1. Garden"].firstMatch.exists)
    }

    func testPickerLayout() {
        let app = launch(["-PickerLayout"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        let rows = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@ AND label CONTAINS %@", "forest_observatory", "Atlas"))
        let recent = rows.firstMatch
        XCTAssertTrue(recent.waitForExistence(timeout: 3))
        XCTAssertTrue(recent.label.contains("新输出"))
        app.buttons["项目"].firstMatch.tap()
        let grouped = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@ AND label CONTAINS %@", "Atlas", "代理 8123 · 完全访问")).firstMatch
        XCTAssertTrue(grouped.waitForExistence(timeout: 3))
        XCTAssertFalse(grouped.label.contains("forest_"))
        app.buttons["全部"].firstMatch.tap()
        // Wait for the list below Recents to finish switching groups.
        XCTAssertTrue(rows.element(boundBy: 1).waitForExistence(timeout: 3))
        XCTAssertEqual(rows.count, 2)
        app.buttons["更多操作"].firstMatch.tap()
        XCTAssertTrue(app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "with proxy 8123")).firstMatch.waitForExistence(timeout: 3))
    }

    func testLongPaneNames() {
        let app = launch(["-LongPaneNames", "-phone.grouping", "window", "-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryXXXL"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        let mix = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Orchestra")).firstMatch
        XCTAssertTrue(mix.waitForExistence(timeout: 3))
        XCTAssertFalse(mix.label.contains("Winter Suite"))
        XCTAssertTrue(mix.label.contains("evening recording session"))
        app.buttons["更多操作"].firstMatch.tap()
        XCTAssertTrue(item("编辑终端备注", in: app).waitForExistence(timeout: 3))
        XCTAssertTrue(item("收藏置顶", in: app).exists)
        item("编辑终端备注", in: app).tap()
        XCTAssertTrue(app.alerts.firstMatch.waitForExistence(timeout: 3))
        app.alerts.firstMatch.buttons["取消"].tap()
    }

    func testPreviewOnlyGrant() {
        let app = launch(["-ProjectPicker", "-BackgroundGrant", "-PreviewOnly"])
        let row = app.buttons["Studio Mix"].firstMatch
        if !row.waitForExistence(timeout: 1) {
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        }
        XCTAssertTrue(row.waitForExistence(timeout: 4))
        row.tap()
        XCTAssertTrue(app.buttons["只读预览"].firstMatch.waitForExistence(timeout: 3))
        for name in ["接管", "续时 2 小时", "结束…"] {
            XCTAssertFalse(app.buttons[name].firstMatch.exists)
        }
    }

    func testBackgroundGrant() {
        let app = launch(["-ProjectPicker", "-BackgroundGrant"])
        let row = app.buttons["Studio Mix"].firstMatch
        if !row.waitForExistence(timeout: 1) {
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        }
        XCTAssertTrue(row.waitForExistence(timeout: 4))
        row.tap()
        XCTAssertTrue(app.buttons["接管"].firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(app.buttons["只读预览"].firstMatch.exists)
        XCTAssertTrue(app.buttons["续时 2 小时"].firstMatch.exists)
        app.buttons["结束…"].firstMatch.tap()
        XCTAssertTrue(app.buttons["结束终端及其进程"].firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(app.staticTexts["未保存的工作可能丢失。"].firstMatch.exists)
    }

    func testCodexProfiles() {
        let app = launch(["-ProjectPicker", "-OpenWindows", "-CodexProfiles"])
        let row = app.buttons["window.start.east"].firstMatch
        if !row.waitForExistence(timeout: 1) {
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        }
        XCTAssertTrue(row.waitForExistence(timeout: 4))
        if !row.isHittable { app.swipeUp() }
        row.tap()
        let start = app.buttons["启动 Codex"].firstMatch
        XCTAssertTrue(start.waitForExistence(timeout: 3))
        start.tap()
        let full = app.buttons["代理 8123 · 完全访问"].firstMatch
        XCTAssertTrue(full.waitForExistence(timeout: 4))
        XCTAssertTrue(app.buttons["默认启动（不套用预设）"].firstMatch.isSelected)
        full.tap()
        XCTAssertTrue(full.isSelected)
        start.tap()
        XCTAssertTrue(app.alerts.buttons["确认启动"].firstMatch.waitForExistence(timeout: 3))
        app.alerts.buttons["取消"].firstMatch.tap()
        XCTAssertTrue(full.isSelected)
        app.buttons["代理 8123 · 默认权限"].firstMatch.tap()
        XCTAssertFalse(full.isSelected)
    }

    func testOpenWindows() {
        let app = launch(["-ProjectPicker", "-OpenWindows"])
        let row = app.buttons["window.start.east"].firstMatch
        if !row.waitForExistence(timeout: 1) {
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        }
        XCTAssertTrue(row.waitForExistence(timeout: 4))
        XCTAssertTrue(row.label.contains("1. Concert"))
        let other = app.buttons["window.start.west"].firstMatch
        XCTAssertTrue(other.waitForExistence(timeout: 3))
        XCTAssertFalse(other.isEnabled)
        if !row.isHittable { app.swipeUp() }
        row.tap()
        XCTAssertTrue(app.buttons["启动 Codex"].firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(app.buttons["新建终端"].firstMatch.exists)
    }

    func testProjectPicker() {
        let app = launch(["-ProjectPicker"])
        let add = app.buttons["pane.newTerminal"].firstMatch
        if !add.waitForExistence(timeout: 1) {
            app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        }
        XCTAssertTrue(add.waitForExistence(timeout: 4))
        XCTAssertFalse(app.staticTexts["可启动的项目"].exists)
        add.tap()
        let row = app.buttons["launch.project.studio"].firstMatch
        XCTAssertTrue(row.waitForExistence(timeout: 4))
        app.buttons["收藏项目"].firstMatch.tap()
        XCTAssertTrue(app.buttons["取消收藏"].firstMatch.waitForExistence(timeout: 3))
        row.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.5)).tap()
        XCTAssertTrue(app.buttons["启动 Codex"].firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(app.buttons["新建终端"].firstMatch.exists)
        // Recent iOS versions dismiss a confirmation popover by tapping outside.
        let cancel = app.buttons.matching(NSPredicate(format: "label IN %@", ["取消", "Cancel"])).firstMatch
        if cancel.exists { cancel.tap() }
        else { app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.83)).tap() }
        XCTAssertTrue(app.buttons["启动 Codex"].firstMatch.waitForNonExistence(timeout: 3))
        XCTAssertTrue(row.waitForExistence(timeout: 3))
    }

    func testPickerEditAndPin() {
        let app = launch(["-PickerEdit"])
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        let options = app.buttons["更多操作"].firstMatch
        XCTAssertTrue(options.waitForExistence(timeout: 3))
        options.tap()
        item("编辑终端备注", in: app).tap()
        let field = app.alerts.firstMatch.textFields.firstMatch
        XCTAssertTrue(field.waitForExistence(timeout: 3))
        field.tap()
        field.typeText("Encore")
        app.alerts.firstMatch.buttons["保存"].tap()
        let renamed = app.cells.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Encore")).firstMatch
        XCTAssertTrue(renamed.waitForExistence(timeout: 3))
        options.tap()
        XCTAssertTrue(app.staticTexts["Encore"].firstMatch.waitForExistence(timeout: 3))
        item("收藏置顶", in: app).tap()
        let favorites = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "收藏")).firstMatch
        XCTAssertTrue(favorites.waitForExistence(timeout: 3))
        favorites.tap()
        XCTAssertTrue(renamed.waitForNonExistence(timeout: 3))
        stable(favorites, samples: 4)
        XCTAssertFalse(renamed.exists)
        favorites.tap()
        XCTAssertTrue(renamed.waitForExistence(timeout: 3))
        options.tap()
        item("取消收藏", in: app).tap()
        XCTAssertTrue(favorites.waitForNonExistence(timeout: 3))
    }

    func testPhotoStudio() {
        let app = launch(["-PhotoStudio"])
        app.buttons["更多输入方式"].firstMatch.tap()
        let camera = item("拍照", in: app)
        XCTAssertTrue(camera.waitForExistence(timeout: 3))
        camera.tap()
        let shutter = app.buttons["拍摄"].firstMatch
        XCTAssertTrue(shutter.waitForExistence(timeout: 5))
        shutter.tap()
        shutter.tap()
        XCTAssertTrue(app.staticTexts["已选 2 / 6"].waitForExistence(timeout: 3))
        app.buttons["标注"].firstMatch.tap()
        let board = app.images["图片标注区域"].firstMatch
        XCTAssertTrue(board.waitForExistence(timeout: 5))
        let undo = app.buttons["撤销"].firstMatch
        for name in ["矩形", "直线", "箭头"] {
            app.buttons[name].firstMatch.tap()
            board.coordinate(withNormalizedOffset: CGVector(dx: 0.2, dy: 0.2))
                .press(forDuration: 0.06, thenDragTo: board.coordinate(withNormalizedOffset: CGVector(dx: 0.7, dy: 0.7)))
            XCTAssertTrue(undo.isEnabled)
        }
        undo.tap()
        app.buttons["重做"].firstMatch.tap()
        app.buttons["第 1 张图片"].firstMatch.tap()
        XCTAssertFalse(undo.isEnabled)
        app.buttons["删除当前图片"].firstMatch.tap()
        app.buttons["删除"].firstMatch.tap()
        let remaining = app.buttons["发送 (1)"].firstMatch
        XCTAssertTrue(remaining.waitForExistence(timeout: 3))
        XCTAssertTrue(undo.isEnabled)
        undo.tap()
        XCTAssertTrue(app.buttons["重做"].firstMatch.isEnabled)
        XCTAssertFalse(app.staticTexts["Received 1"].exists)
        remaining.tap()
        XCTAssertTrue(app.staticTexts["Received 1"].waitForExistence(timeout: 5))
    }

    func testPhotoStudioLimitAndCancel() {
        let app = launch(["-PhotoStudio"])
        app.buttons["更多输入方式"].firstMatch.tap()
        item("拍照", in: app).tap()
        let shutter = app.buttons["拍摄"].firstMatch
        XCTAssertTrue(shutter.waitForExistence(timeout: 5))
        for _ in 0..<6 { shutter.tap() }
        let send = app.buttons["发送 (6)"].firstMatch
        XCTAssertTrue(send.waitForExistence(timeout: 5))
        XCTAssertFalse(app.buttons["相册"].firstMatch.isEnabled)
        XCTAssertFalse(app.buttons["拍照"].firstMatch.isEnabled)
        app.buttons["取消"].firstMatch.tap()
        app.buttons["放弃"].firstMatch.tap()
        XCTAssertTrue(app.buttons["更多输入方式"].firstMatch.waitForExistence(timeout: 4))
        XCTAssertFalse(app.staticTexts["Received 6"].exists)
    }

    func testPhotoStudioBackgroundAndRotation() {
        let app = launch(["-PhotoStudio", "-RejectFirst"])
        app.buttons["更多输入方式"].firstMatch.tap()
        item("拍照", in: app).tap()
        let shutter = app.buttons["拍摄"].firstMatch
        XCTAssertTrue(shutter.waitForExistence(timeout: 6))
        shutter.tap()
        app.buttons["标注"].firstMatch.tap()
        let board = app.images["图片标注区域"].firstMatch
        XCTAssertTrue(board.waitForExistence(timeout: 5))
        board.coordinate(withNormalizedOffset: CGVector(dx: 0.1, dy: 0.9))
            .press(forDuration: 0.1, thenDragTo: board.coordinate(withNormalizedOffset: CGVector(dx: 0.6, dy: 0.2)))
        let send = app.buttons["发送 (1)"].firstMatch
        XCTAssertTrue(send.isEnabled)
        XCUIDevice.shared.orientation = .landscapeLeft
        defer { XCUIDevice.shared.orientation = .portrait }
        // Orientation notifications can precede the end of the rotation animation.
        let undo = app.buttons["撤销"].firstMatch
        let landscape = NSPredicate { _, _ in
            let frame = app.frame
            return frame.width > frame.height && frame.contains(send.frame) &&
                send.isHittable && board.isHittable && undo.isHittable
        }
        let visible = XCTNSPredicateExpectation(predicate: landscape, object: app)
        XCTAssertEqual(XCTWaiter.wait(for: [visible], timeout: 3), .completed)
        XCUIDevice.shared.orientation = .portrait
        XCUIDevice.shared.press(.home)
        app.activate()
        XCTAssertTrue(board.waitForExistence(timeout: 6))
        XCTAssertFalse(app.staticTexts["Received 1"].exists)
        XCTAssertTrue(app.buttons["撤销"].firstMatch.isEnabled)
        XCTAssertTrue(send.isEnabled)
        send.tap()
        XCTAssertTrue(app.alerts["图片处理失败"].waitForExistence(timeout: 4))
        app.alerts.buttons["好"].firstMatch.tap()
        XCTAssertTrue(app.buttons["撤销"].firstMatch.isEnabled)
        XCTAssertFalse(app.staticTexts["Received 1"].exists)
        send.tap()
        XCTAssertTrue(app.staticTexts["Received 1"].waitForExistence(timeout: 4))
    }

    func testGalleryPendingFrame() {
        let app = launch(["-Gallery", "-PendingFrame"])
        let first = app.images["输入区图片 1"].firstMatch
        let last = app.images["输入区图片 2"].firstMatch
        XCTAssertTrue(first.waitForExistence(timeout: 4))
        XCTAssertTrue(last.exists)
        XCTAssertFalse(app.images["输入区图片 3"].exists)
        XCTAssertFalse(app.staticTexts["最近"].exists)
        XCTAssertFalse(app.buttons["预览本机粘贴的图片，共 3 张"].exists)
        XCTAssertEqual(first.frame.minY, last.frame.minY, accuracy: 1)
        XCTAssertLessThan(first.frame.maxX, last.frame.minX)
        last.tap()
        XCTAssertTrue(app.staticTexts["2 / 2"].waitForExistence(timeout: 4))
        app.buttons["完成"].firstMatch.tap()
    }

    func testGalleryInline() {
        let app = launch(["-Gallery", "-Inline"])
        for i in 1...2 {
            let keyboard = app.buttons["打开键盘"].firstMatch
            if keyboard.exists { keyboard.tap() }
            XCTAssertTrue(app.buttons["收起键盘"].firstMatch.waitForExistence(timeout: 3))
            let image = app.images["输入区图片 \(i)"].firstMatch
            XCTAssertTrue(image.waitForExistence(timeout: 4))
            image.tap()
            XCTAssertTrue(app.images["图片大图"].firstMatch.waitForExistence(timeout: 4))
            XCTAssertTrue(app.staticTexts["\(i) / 2"].exists)
            app.buttons["完成"].firstMatch.tap()
        }
    }

    func testGallery() {
        let app = launch(["-Gallery"])
        let large = app.images["图片大图"].firstMatch
        XCTAssertFalse(app.buttons["预览本机粘贴的图片，共 2 张"].exists)
        let output = app.descendants(matching: .any)["terminal.output"].firstMatch
        XCTAssertTrue(output.waitForExistence(timeout: 3))
        output.coordinate(withNormalizedOffset: CGVector(dx: 0.09, dy: 0.5)).tap()
        let tile = app.buttons["打开第 1 张"].firstMatch
        XCTAssertTrue(tile.waitForExistence(timeout: 4))
        tile.tap()
        XCTAssertTrue(large.waitForExistence(timeout: 4))
        large.doubleTap()
        large.doubleTap()
        large.swipeLeft()
        XCTAssertTrue(app.staticTexts["2 / 2"].waitForExistence(timeout: 3))
        app.buttons["完成"].firstMatch.tap()
    }

    func testPeek() {
        let app = launch(["-Peek"])
        let back = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "切回 ")).firstMatch
        XCTAssertTrue(back.waitForExistence(timeout: 3))
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        let row = app.cells.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Violin")).firstMatch
        XCTAssertTrue(row.waitForExistence(timeout: 3))
        row.press(forDuration: 2)
        let released = app.cells.buttons.matching(NSPredicate(format: "label CONTAINS %@", "命令已完成")).firstMatch
        XCTAssertTrue(released.waitForExistence(timeout: 3))
        XCTAssertFalse(app.staticTexts["松开返回"].exists)
        row.tap()
        XCTAssertTrue(back.waitForExistence(timeout: 3))
        XCTAssertFalse(app.navigationBars["项目与终端"].exists)
        XCUIDevice.shared.orientation = .landscapeLeft
        defer { XCUIDevice.shared.orientation = .portrait }
        XCTAssertTrue(back.waitForExistence(timeout: 3))
        back.press(forDuration: 1)
        XCTAssertFalse(app.staticTexts["松开返回"].exists)
    }

    func testPaneMenu() {
        let app = launch()
        app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Piano")).firstMatch.tap()
        app.buttons.matching(identifier: "更多操作").element(boundBy: 1).tap()
        let change = item("切换到此终端", in: app)
        XCTAssertTrue(change.waitForExistence(timeout: 3))
        stable(change, samples: 6)
    }
}
