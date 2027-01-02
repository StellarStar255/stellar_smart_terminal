// Appended to an isolated copy of Link.swift by scripts/check_phone_simulator.py.
extension Link {
    func startSceneCheck() {
        guard !didStart else { return }
        didStart = true
        Task { await runChecks(scene: true) }
    }

    func runWindows() async {
        let result = URL.documentsDirectory.appending(path: "result")
        func stage(_ text: String) { try! text.write(to: result, atomically: true, encoding: .utf8) }
        func wait(_ predicate: () -> Bool) async {
            for _ in 0..<150 {
                if predicate() { return }
                try? await Task.sleep(for: .milliseconds(50))
            }
            preconditionFailure("Window transition timed out")
        }
        stage("pairing")
        connect(#"TEST_INVITATION"#)
        await wait { self.control && self.saved != nil && self.sharedWindows.count == 2 && !self.projects.isEmpty }
        let pin = saved!.pin
        for i in 0..<5 {
            stage("resume missing pane \(i)")
            disconnect()
            UserDefaults.standard.set("ended-session", forKey: "lastPane." + pin)
            reconnect()
            await wait { self.missingSession && self.waitingForTerminal && self.sharedWindows.count == 2 }
            let first = sharedWindows[0], second = sharedWindows[1]
            precondition(first.name == second.name && first.project.isEmpty && !second.project.isEmpty)
            precondition(!create("shell", project: second.project, window: first))
            stage("launch after missing pane \(i)")
            precondition(create("shell", project: second.project, window: second))
            await wait { self.screen == "Sketch \(i)" && !self.sending }
            stage("restore controls \(i)")
            await wait { self.control && !self.missingSession && !self.switching && !self.waitingForTerminal }
            precondition(panes.first { $0.id == target }?.windowID == second.id)
            stage("project commands \(i)")
            await wait { self.presetAccess == true }
            fetchPresets()
            await wait { self.presetCatalog?.origin == self.menuContext && self.presetCatalog != nil }
            let catalog = presetCatalog!
            precondition(catalog.project == "Gallery" && catalog.items.map(\.scope) == ["project", "global"])
            if i == 0 {
                let first = catalog.items[0]
                precondition(first.text == "echo line\necho curve")
                precondition(runPreset(first))
                await wait { !self.sending }
                precondition(error.isEmpty)
                fetchPresets()
                await wait { self.presetCatalog?.items.first?.text == "echo circle" }
                precondition(!runPreset(first))
            } else {
                precondition(catalog.items.first?.text == "echo circle")
            }
            fetchPresets()
            await wait { self.presetRequest == nil }
            precondition(presetCatalog?.items.count == 2)
        }
        stage("PASS")
    }

    func runStress() async {
        let result = URL.documentsDirectory.appending(path: "result")
        func stage(_ text: String) { try! text.write(to: result, atomically: true, encoding: .utf8) }
        func wait(_ ready: () -> Bool) async {
            for _ in 0..<1000 {
                if ready() { return }
                try? await Task.sleep(for: .milliseconds(5))
            }
            preconditionFailure("stress timeout")
        }
        stage("pair")
        connect(#"TEST_INVITATION"#)
        await wait { self.control && self.panes.count == 2 }
        let first = target
        let second = panes.first { $0.id != first }!.id
        let ws = socket
        var expected: [String: String] = [:]
        for index in 0..<120 {
            let destination = index.isMultiple(of: 2) ? first : second
            stage("write \(index)")
            let old = target
            let pending = replacement(for: "old")
            var recognition = beginDictation()!
            let picker = composerContext!
            if old != destination {
                if index == 1 { select(destination) }
                else {
                    precondition(previousPane?.id == destination)
                    if index.isMultiple(of: 8) {
                        beginPeek(previousPane!)
                        endPeek()
                    }
                    choose(previousPane!)
                }
            }
            await wait { self.target == destination && !self.switching && self.control }
            if old != destination {
                precondition(!canReplace(pending!) && !acceptsSelection(picker))
                precondition(!applyDictation("delayed", session: &recognition))
                typeKey("return", to: old)
                precondition(!sending && keystrokes.isEmpty)
            }
            precondition(draft == (expected[destination] ?? ""))
            let note = "乐谱 🎻 " + String(index)
            draft = note
            expected[destination] = note
            for char in String(format: "leaf%04d", index) { type(String(char), to: destination) }
            typeKey("return", to: destination)
            await wait { !self.sending && self.keystrokes.isEmpty }
            precondition(socket === ws && target == destination && error.isEmpty && peek == nil)
        }
        disconnect()
        stage("PASS")
    }

    private func checkDetailedPhoto() async {
        // Deterministic RGB noise exceeds the upload limit at the first quality.
        let n = 2048
        let context = CGContext(data: nil, width: n, height: n, bitsPerComponent: 8, bytesPerRow: n * 4,
                                space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
        let pixels = context.data!.assumingMemoryBound(to: UInt32.self)
        var seed: UInt32 = 13
        for i in 0..<(n * n) {
            seed = seed &* 1664525 &+ 1013904223
            pixels[i] = seed >> 8
        }
        let png = UIImage(cgImage: context.makeImage()!).pngData()!
        let jpeg = try! await PhotoEncoder.encode(png)
        precondition(jpeg.count <= 4 * 1024 * 1024)
        precondition(UIImage(data: jpeg)?.size == CGSize(width: n, height: n))
    }

    private func checkStudioExport() async {
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        let size = CGSize(width: 640, height: 320)
        let jpeg = UIGraphicsImageRenderer(size: size, format: format).jpegData(withCompressionQuality: 0.9) { context in
            UIColor.white.setFill()
            context.fill(CGRect(origin: .zero, size: size))
        }
        let original = StudioPhoto(jpeg: jpeg)
        var batch = [original]
        for tool in PhotoMark.Tool.allCases {
            var photo = StudioPhoto(jpeg: jpeg)
            let mark = PhotoMark(tool: tool, tint: .red, thickness: 0.012,
                                 start: CGPoint(x: 0.75, y: 0.75), end: CGPoint(x: 0.25, y: 0.25))
            photo.append(mark)
            photo.undoLast()
            precondition(photo.marks.isEmpty && photo.redo.count == 1)
            photo.redoLast()
            precondition(photo.marks.count == 1 && photo.redo.isEmpty)
            batch.append(photo)
            photo.undoLast()
            photo.append(mark)
            precondition(photo.redo.isEmpty)
        }
        let images = try! await StudioPhoto.prepare(batch + [original, original])
        precondition(images.count == 6 && images[0] == jpeg && images[4] == jpeg && images[5] == jpeg)
        for i in 1...3 {
            let image = UIImage(data: images[i])!.cgImage!
            precondition(image.width == 640 && image.height == 320 && images[i].count <= 4 * 1024 * 1024)
            let context = CGContext(data: nil, width: 640, height: 320, bitsPerComponent: 8, bytesPerRow: 640 * 4,
                                    space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
            // Raw image bytes already start at the top row.
            context.draw(image, in: CGRect(origin: .zero, size: size))
            let pixels = context.data!.assumingMemoryBound(to: UInt8.self)
            func red(_ x: Int, _ y: Int) -> Bool {
                let start = (640 * y + x) * 4
                return pixels[start] > 180 && pixels[start + 1] < 130
            }
            precondition(red(160, 80) && !red(20, 20))
            precondition(red(320, 80) == (i == 1) && red(320, 160) == (i != 1))
            precondition(red(190, 80) == (i != 2))
        }
    }

    private func checkPhotoHistory() {
        let client = Link()
        let key = DraftKey(computer: "orchard", pane: "pear", persistent: false)
        client.connected = true
        client.target = "branch"
        client.draftKey = key
        client.panes = [Pane(session: key.pane, id: client.target, name: "Pear")]
        let jpeg = Data(repeating: 1, count: 4 * 1024 * 1024)
        for _ in 0..<7 { client.rememberPhoto(jpeg, id: UUID(), key: key) }
        precondition(client.pastedPhotos.count == 6)
        for index in 0..<14 {
            let token = UUID()
            for _ in 0..<2 { client.rememberPhoto(Data([UInt8(index)]), id: token, key: key) }
        }
        precondition(client.pastedPhotos.map(\.data) == (2..<14).map { Data([UInt8($0)]) })
        func echo(_ count: Int, caret: Int? = nil) {
            let labels = (0..<count).map { "[Image #\($0 + 1)]" }
            let line = "› " + labels.joined(separator: " ")
            client.screen = line
            client.cursor = caret ?? line.utf16.count
            client.reconcilePhotos()
        }
        echo(1)
        precondition(client.inlinePhotos.map(\.data) == [Data([2])])
        echo(12)
        precondition(client.inlinePhotos.count == 12)
        let surface = TerminalSurface.Surface()
        surface.frame = CGRect(x: 0, y: 0, width: 300, height: 300)
        for count in [1, 2, 3, 6, 12] {
            let markers = (1...count).map { "[Image #\($0)]" }.joined(separator: " ")
            let content = "Plum\n\n\n\n\n\n\n› " + markers
            surface.render(content, colors: (3...7).map { [$0, 0x353445] }, cursor: content.utf16.count,
                           size: 12, holdCaret: false, width: 300)
            let local = Array(client.inlinePhotos.prefix(count))
            surface.showPreviews(local)
            surface.layoutIfNeeded()
            let tiles = surface.subviews.compactMap { $0 as? UIImageView }.filter { !$0.isHidden }
            precondition(tiles.count == count)
            let layout = surface.output.layoutManager
            func top(_ i: Int) -> CGFloat {
                layout.lineFragmentRect(forGlyphAt: layout.glyphIndexForCharacter(at: i), effectiveRange: nil).minY
            }
            for (tile, photo) in zip(tiles, local) {
                let rect = tile.frame
                precondition(rect.minY >= top(7) && rect.maxY <= top(11) && rect.maxX <= 300)
                precondition(surface.previewID(at: CGPoint(x: rect.midX, y: rect.midY)) == photo.id)
            }
        }
        echo(11, caret: "› [Image #1] ".utf16.count)
        precondition(client.inlinePhotos.map(\.data) == ([2] + Array(4..<14)).map { Data([UInt8($0)]) })
        echo(0)
        precondition(client.inlinePhotos.isEmpty)
        client.finishPhotoInput()
        precondition(client.inlinePhotos.isEmpty && client.pastedPhotos.count == 12)
        let token = UUID()
        client.rememberPhoto(Data([42]), id: token, key: key)
        precondition(client.inlinePhotos.isEmpty)
        echo(1)
        precondition(client.inlinePhotos.map(\.id) == [token])
        client.disconnect(retainExpiry: true)
        precondition(client.pastedPhotos.isEmpty)
        client.connected = true
        client.target = "branch"
        client.draftKey = key
        client.panes = [Pane(session: key.pane, id: client.target, name: "Pear")]
        precondition(client.inlinePhotos.map(\.id) == [token])
        client.panes = [Pane(session: "new", id: client.target, name: "Pear")]
        precondition(client.pastedPhotos.isEmpty)
        client.disconnect()
        precondition(client.photoHistory.isEmpty)

        let header = "🌳 Orchard\n"
        let prompt = "› [Image #1] 描述\n  [Image #2]"
        let screen = header + "\n\n\n" + prompt
        let slot = TerminalSurface.Surface.previewSlot(in: screen, cursor: screen.utf16.count)
        precondition(slot?.first == header.utf16.count && slot?.prompt == header.utf16.count + 3 && slot?.count == 2)
        for other in [header + prompt, header + "\n\n› Hello", header + "\n\n› [Image #2]", header + "\n\n[Image #1]"] {
            precondition(TerminalSurface.Surface.previewSlot(in: other, cursor: other.utf16.count) == nil)
        }
    }

    private func checkSpeechAfterPhoto() async {
        precondition(sentImage && !sending)
        let view = TerminalSurface.Surface()
        view.frame = CGRect(x: 0, y: 0, width: 340, height: 140)
        var listening = false
        var initialHint = true
        var commits: [String] = []
        view.input.expectsDictation = {
            defer { initialHint = false }
            return initialHint || listening
        }
        view.input.sendText = { commits.append($0) }
        view.input.sendKey = { _ in preconditionFailure("unexpected key during dictation") }
        func frame(_ prefix: String) {
            let prompt = prefix + "\n> "
            view.render(prompt, colors: [[1, 0x363349]], cursor: prompt.utf16.count,
                        size: 14, holdCaret: false, width: 340)
            view.layoutIfNeeded()
        }
        frame("Album")
        view.input.insertText("春")
        for i in 1...5 {
            frame("Album \(i)")
            try? await Task.sleep(for: .milliseconds(90))
        }
        listening = true
        precondition(commits.isEmpty && view.input.text == "春")
        view.input.insertText("天的花园")
        view.input.insertText("\n")
        view.layoutIfNeeded()
        precondition(view.bar.isHidden)
        let context = CGContext(data: nil, width: 340, height: 140, bitsPerComponent: 8,
                                bytesPerRow: 340, space: CGColorSpaceCreateDeviceGray(),
                                bitmapInfo: CGImageAlphaInfo.none.rawValue)!
        context.translateBy(x: 0, y: 140)
        context.scaleBy(x: 1, y: -1)
        view.layer.render(in: context)
        let pixels = context.data!.assumingMemoryBound(to: UInt8.self)
        let row = Int(view.input.frame.midY) * 340
        precondition(pixels[row + 320] > 0 && pixels[row + 240] == pixels[row + 320])
        listening = false
        for _ in 0..<30 where commits.isEmpty { try? await Task.sleep(for: .milliseconds(50)) }
        view.layoutIfNeeded()
        precondition(commits == ["春天的花园"] && !view.bar.isHidden)
    }

    private func checkPickerNames() {
        let picker = Link()
        func voice(_ id: String, _ title: String, _ split: Int, _ window: String, _ project: String = "Suite") -> Pane {
            Pane(session: id, id: id, name: "Stage-Suite · " + title + "-" + project + " · " + String(split),
                 window: "Stage-Suite", windowID: window, project: project, projectID: project)
        }
        picker.panes = [voice("a", "Violin", 1, "stage-a"), voice("b", "Violin", 1, "stage-b"),
                        voice("c", "Violin #1", 1, "stage-b"), voice("d", "Violin", 2, "stage-a")]
        let titles = picker.paneTitles
        precondition(picker.panes.map(titles.listTitle) == ["Violin #2", "Violin #3", "Violin #1", "Violin · 2"])
        for pane in picker.panes {
            precondition(picker.matchingPanes(titles.listTitle(pane)).map(\.id) == [pane.id])
        }
        precondition(picker.matchingPanes("Violin-Suite").count == 3)
        precondition(picker.paneGroups("", by: "window").map(\.title) == ["Suite #1", "Suite #2"])
        precondition(picker.paneGroups("Violin #3", by: "window").map(\.title) == ["Suite #2"])
        precondition(picker.paneGroups("Suite #2", by: "window").first?.panes.map(\.id) == ["b", "c"])
        picker.panes[1].state = "waiting"
        precondition(picker.paneGroups("", by: "window", filter: .waiting).map(\.title) == ["Suite #2"])
        picker.panes.append(voice("e", "Brass", 1, "stage-b", "Concert"))
        precondition(picker.paneGroups("Violin #3", by: "window").map(\.title) == ["Stage-Suite"])
        precondition(picker.paneGroups("", by: "project").map(\.title) == ["Suite", "Concert"])
        precondition(picker.paneGroups("", by: "all").first?.panes.count == 5)
        let preset = voice("f", "Flute (with proxy 8123 & full access)", 1, "stage-a")
        let other = voice("g", "Flute (with proxy)", 1, "stage-a")
        picker.panes = [preset, other]
        let rows = picker.paneTitles
        precondition(rows.row(preset, projectFirst: true, group: "") == ("Suite", "Flute #1"))
        precondition(rows.row(preset, projectFirst: false, group: "Suite") == ("Flute #1", "代理 8123 · 完全访问"))
        precondition(picker.matchingPanes("Flute #2").map(\.id) == ["g"])
        precondition(picker.matchingPanes("代理 8123").map(\.id) == ["f"])
        precondition(picker.matchingPanes("full access").map(\.id) == ["f"])
        let renamed = PaneTitles([preset], aliases: ["f": "Melody"])
        precondition(renamed.row(preset, projectFirst: true, group: "") == ("Melody", "Suite"))
        picker.panes += [voice("h", "Flute (with proxy)", 1, "stage-b", "Garden"),
                         voice("i", "Flute", 1, "stage-c", "Orchard")]
        let layout = picker.paneTitles
        picker.updateWindows([["id":"stage-c","name":"Orchard"], ["id":"stage-a","name":"Suite"],
                              ["id":"stage-b","name":"Garden"]])
        let sections = picker.paneGroups("", by: "window")
        precondition(sections.allSatisfy(layout.isWindow))
        precondition(sections.map(\.id) == ["stage-c", "stage-a", "stage-b"])
        precondition(sections.map { layout.isMultiWindow($0.id) } == [false, true, false])
        precondition(layout.row(picker.panes[2], projectFirst: true, group: "", single: true) == ("Garden", "Flute · 代理"))
        precondition(picker.paneGroups("8123", by: "window").first.map { layout.isMultiWindow($0.id) } == true)
        picker.panes.append(voice("second", "Harp", 1, "stage-d"))
        picker.updateWindows([["id":"stage-d","name":"Suite"], ["id":"stage-a","name":"Suite"]])
        let duplicates = picker.paneGroups("", by: "window")
        precondition(duplicates.prefix(2).map(\.title) == ["Suite #1", "Suite #2"])
        precondition(picker.paneGroups("8123", by: "window").first?.title == "Suite #2")
        let generated = Pane(session: "j", id: "j", name: "Stage · Suite · Codex · 1",
                             window: "Stage", windowID: "stage", project: "Suite")
        let custom = Pane(session: "k", id: "k", name: "Stage · Suite · Notes · 1",
                          window: "Stage", windowID: "stage", project: "Suite")
        let card = PaneTitles([generated, custom], aliases: [:])
        precondition(card.windowRows == ["j": "Codex", "k": "Suite · Notes"])
        precondition(PaneTitles([generated, custom], aliases: ["j": "Suite · Shell"]).windowRows["j"] == "Suite · Shell")
        precondition(PaneTitles([generated], aliases: [:]).windowRows.isEmpty)
        let large = (0..<256).map { voice(String($0), $0 < 128 ? "Bass" : "Bass #" + String($0 - 127), 1, "stage") }
        let numbered = PaneTitles(large, aliases: [:])
        precondition(Set(large.map(numbered.listTitle)).count == large.count)
    }

    private func checkPaneSignals() {
        let sample = Link()
        sample.connected = true
        sample.target = "map"
        let current = Pane(session: "map", state: "output", unread: true, id: "map", name: "Map")
        let printing = Pane(session: "leaf", state: "output", unread: true, id: "leaf", name: "Leaves")
        let finished = Pane(session: "rose", state: "done", unread: true, id: "rose", name: "Roses")
        let failed = Pane(session: "fern", state: "failed", id: "fern", name: "Ferns")
        let waiting = Pane(session: "seed", state: "waiting", id: "seed", name: "Seeds")
        sample.panes = [current]
        precondition(sample.reminderBadge.signal == nil)
        sample.panes.append(printing)
        precondition(sample.reminderBadge.signal == .output)
        sample.panes.append(finished)
        precondition(sample.reminderBadge.signal == .done)
        sample.panes.append(failed)
        precondition(sample.reminderBadge.signal == .failed)
        sample.panes.append(waiting)
        sample.panes.append(Pane(session: "oak", state: "waiting", id: "oak", name: "Oaks"))
        precondition(sample.reminderBadge == ReminderBadge(signal: .waiting, waiting: 2))
        precondition(sample.attentionPanes.map(\.id) == ["seed", "oak", "fern", "rose", "leaf"])
        let origin = sample.menuContext
        var viewed = finished
        viewed.unread = false
        sample.panes = [current, viewed, Pane(session: "seed", id: "seed", name: "Seeds")]
        precondition(sample.signal(for: viewed) == .done && sample.reminderBadge.signal == nil)
        sample.chooseReminder(waiting, signal: .waiting, from: origin)
        precondition(!sample.menuWarning.isEmpty && sample.target == "map" && !sample.switching)
        sample.notice = PhoneEvent(["id": "1", "target": "seed", "kind": "alert", "time": "123"])
        precondition(sample.reminderBadge.signal == .failed)
        sample.notice = nil
        sample.panes = [current, Pane(session: "new", state: "waiting", id: "seed", name: "New seeds")]
        precondition(!sample.acceptsPane(waiting, from: origin))
        sample.panes = (0..<120).map { Pane(session: String($0), state: "waiting", id: String($0), name: "Tree") }
        precondition(sample.reminderBadge.waiting == 120)
        sample.panes = []
        precondition(sample.reminderBadge.signal == nil && sample.attentionPanes.isEmpty)
    }

    private func checkTableColumns(_ surface: TerminalSurface.Surface) {
        func field(_ text: String, _ width: Int) -> String {
            let used = text.reduce(0) { $0 + TerminalGrid.cells($1) }
            return text + String(repeating: " ", count: width - used)
        }
        let rule = "  " + [26, 20, 10].map { String(repeating: "─", count: $0) }.joined(separator: "  ")
        let entries = [("Region", "Season", "Open"), ("东区、西区、南区", "早春，雨季", "✅"),
                       ("North", "May", "✅"), ("花园（南门）", "周日。", "⚠️"), ("「湖畔」", "晴：午后", "🌤️")]
        let rows = entries.map { "   " + field($0.0, 28) + field($0.1, 22) + $0.2 }
        let table = rows.flatMap { [$0, rule] }.joined(separator: "\n")
        for (size, width): (CGFloat, CGFloat) in [(11, 365), (14, 365), (14, 640)] {
            surface.frame.size.width = width
            surface.render(table, cursor: nil, size: size, holdCaret: false, width: width)
            surface.layoutIfNeeded()
            let block = surface.subviews.compactMap { $0 as? TerminalBlock }.first
            let view = block?.label ?? surface.output
            precondition(view.text == table)
            view.layoutManager.ensureLayout(for: view.textContainer)
            for column in [1, 2] {
                let positions = entries.enumerated().map { i, entry -> CGFloat in
                    let line = (table as NSString).range(of: rows[i])
                    let value = column == 1 ? entry.1 : entry.2
                    let index = (table as NSString).range(of: value, options: [], range: line).location
                    let pos = view.position(from: view.beginningOfDocument, offset: index)!
                    return view.caretRect(for: pos).minX
                }
                precondition(positions.max()! - positions.min()! < 0.6)
            }
        }
    }

    private func checkPaddedTable(_ surface: TerminalSurface.Surface) {
        let rule = "  " + String(repeating: "─", count: 32) + "  " + String(repeating: "─", count: 35)
        let rows = ["   书名" + String(repeating: " ", count: 30) + "借阅状态",
                    "   月亮🌙" + String(repeating: " ", count: 28) + "周末可借",
                    "   森林里的故事" + String(repeating: " ", count: 22) + "归还期限为下周三"]
        let source = (rows + ["› "]).joined(separator: "\n" + rule + "\n")
        let color = (source as NSString).range(of: "周末")
        for width: CGFloat in [365, 240, 365] {
            surface.frame.size = CGSize(width: width, height: 640)
            surface.render(source, colors: [[color.location, 2, 0xff9900, -1]], cursor: source.utf16.count,
                           size: 14, holdCaret: false, width: width)
            surface.layoutIfNeeded()
            let view = surface.output
            let text = view.text! as NSString
            let layout = view.layoutManager
            layout.ensureLayout(for: view.textContainer)
            func box(_ word: String) -> CGRect {
                let glyph = layout.glyphIndexForCharacter(at: text.range(of: word).location)
                return layout.boundingRect(forGlyphRange: NSRange(location: glyph, length: 1), in: view.textContainer)
            }
            let value = box("周末")
            precondition(abs(box("月亮").midY - value.midY) < 1)
            precondition(abs(box("借阅").minX - value.minX) < 1 && abs(box("归还").minX - value.minX) < 1)
            precondition(box("三").maxX <= width && abs(box("三").midY - box("归还").midY) < 1)
            let hit = surface.mouseHit(at: CGPoint(x: value.midX, y: value.midY), screen: source)
            precondition(hit?.row == 2 && hit?.offset == 35)
            precondition(view.originalSelection(NSRange(location: 0, length: text.length)) == source)
            precondition(view.textStorage.attribute(.foregroundColor, at: text.range(of: "周末").location,
                                                     effectiveRange: nil) as? UIColor == TerminalColors.color(0xff9900))
            precondition(surface.bar.frame.minY == view.caretRect(for: view.endOfDocument).minY)
        }
    }

    private func checkNarrowReader(_ surface: TerminalSurface.Surface) {
        let divider = String(repeating: "─", count: 32) + "  " + String(repeating: "─", count: 40)
        let detail = "周末开放，读者可在服务台领取本月新书目录"
        let pair = "月亮🌙" + String(repeating: " ", count: 28) + detail
        let many = String(repeating: "──────────────  ", count: 2) + "──────────────────"
        let code = "~~~\nlet titles = shelf.availableBooks.map { $0.title }\n~~~"
        let grid = "Book            Kind            Shelf\n" + many + "\nFerns           Field guide     East"
        let footer = "Search    the library for a picture book"
        let source = ["An afternoon at the library", divider, pair, divider, "", grid, "", code, "",
                      String(repeating: "─", count: 90), footer].joined(separator: "\n")
        let color = (source as NSString).range(of: "周末")
        for width: CGFloat in [185, 290, 185] {
            surface.frame.size = CGSize(width: width, height: 1200)
            surface.render(source, colors: [[color.location, 2, 0xff9900, -1]], cursor: source.utf16.count,
                           size: 14, holdCaret: false, width: width)
            surface.layoutIfNeeded()
            let view = surface.output
            func tap(_ word: String, in label: UITextView) -> TerminalSurface.Surface.MouseHit? {
                let glyph = label.layoutManager.glyphIndexForCharacter(at: (label.text as NSString).range(of: word).location)
                let box = label.layoutManager.boundingRect(forGlyphRange: NSRange(location: glyph, length: 1),
                                                           in: label.textContainer)
                return surface.mouseHit(at: label.convert(CGPoint(x: box.midX, y: box.midY), to: surface), screen: source)
            }
            let display = view.text! as NSString
            precondition(display.contains("月亮🌙\n周末开放") && display.hasSuffix(footer))
            precondition(view.originalSelection(display.range(of: "月亮🌙\n" + detail)) == pair)
            let stackedHit = tap("周末", in: view)
            precondition(stackedHit?.row == 2 && stackedHit?.offset == 32 && stackedHit?.line == pair)
            precondition(view.originalSelection(display.range(of: "月亮🌙")) == "月亮🌙")
            precondition(view.originalSelection(NSRange(location: 0, length: display.length)) == source)
            let value = display.range(of: "周末").location
            let tint = view.textStorage.attribute(.foregroundColor, at: value, effectiveRange: nil) as? UIColor
            precondition(tint == TerminalColors.color(0xff9900))
            let prose = view.textStorage.attribute(.paragraphStyle, at: 0, effectiveRange: nil) as? NSParagraphStyle
            precondition(prose?.lineBreakMode == .byWordWrapping)
            for (name, expected) in [("月亮", 2), ("周末", 2), ("Book", 5), ("Ferns", 7), ("let titles", 10), ("Search", 14)] {
                let index = display.range(of: name).location
                let pos = view.position(from: view.beginningOfDocument, offset: index)!
                let y = view.caretRect(for: pos).midY
                precondition(surface.sourceRow(at: CGPoint(x: 3, y: y)) == expected, name)
            }
            precondition(surface.bar.frame.minY == view.caretRect(for: view.endOfDocument).minY)
            let layout = view.layoutManager
            var lines = 0
            let rule = display.range(of: String(repeating: "─", count: 90))
            layout.enumerateLineFragments(forGlyphRange: layout.glyphRange(forCharacterRange: rule, actualCharacterRange: nil)) {
                _, _, _, _, _ in lines += 1
            }
            precondition(lines == 1)
            precondition(surface.blocks.count == 2)
            for (_, block) in surface.blocks {
                block.layoutIfNeeded()
                precondition(block.contentSize.width > 400 && block.contentSize.height == block.bounds.height)
                block.contentOffset.x = 40
                precondition(block.label.text == grid || block.label.text == code)
                if block.label.text == grid {
                    let hit = tap("Kind", in: block.label)
                    precondition(hit?.row == 5 && hit?.offset == 16)
                }
            }
            // A pause must hide the caret without replacing the TextKit storage
            // or losing a code block's independent horizontal scroll position.
            let marker = NSAttributedString.Key("checkLayoutReuse")
            view.textStorage.addAttribute(marker, value: "kept", range: NSRange(location: 0, length: 1))
            for paused in [true, false] {
                surface.render(source, colors: [[color.location, 2, 0xff9900, -1]],
                               cursor: paused ? nil : source.utf16.count, size: 14,
                               holdCaret: false, width: width, paused: paused)
                surface.layoutIfNeeded()
                precondition(surface.bar.isHidden == paused)
                precondition(view.textStorage.attribute(marker, at: 0, effectiveRange: nil) as? String == "kept")
                precondition(surface.blocks.allSatisfy { $0.view.contentOffset.x == 40 })
            }
            surface.render(source + "s", cursor: source.utf16.count + 1, size: 14, holdCaret: false, width: width)
            surface.layoutIfNeeded()
            precondition(surface.blocks.allSatisfy { $0.view.contentOffset.x == 40 })
        }
        for width: CGFloat? in [650, nil] {
            surface.frame.size.width = width ?? 900
            surface.render(source, cursor: nil, size: 14, holdCaret: false, width: width)
            surface.layoutIfNeeded()
            precondition(surface.output.text == source && surface.blocks.isEmpty && surface.regions.frames.isEmpty)
        }
        surface.frame.size.width = 180
        surface.render(source, colors: [[2, 0x222222]], cursor: color.location, size: 14, holdCaret: false, width: 180)
        precondition(surface.output.text.contains(pair))
    }

    private func checkCursorEditing() {
        let steps = TerminalSurface.Surface.promptSteps
        let text = "Music\n› 春天🎵abc"
        let end = text.utf16.count
        precondition(steps(text, end, end - 6) == -5)
        precondition(steps(text, end - 6, end) == 5)
        precondition(steps(text, end, end - 4) == nil) // Mid-surrogate.
        precondition(steps("› e\u{301}!", 5, 3) == nil)
        precondition(steps("› e\u{301}!", 5, 2) == -2)
        precondition(steps(text, end, 1) == nil)
        precondition(steps(text, end, 6) == nil)
        precondition(steps("playing", 3, 1) == nil)
        precondition(steps("› [Image #1] notes", 17, 2) == nil)
        precondition(steps("› " + String(repeating: "x", count: 40), 42, 2) == nil)
        let origin = menuContext
        let stale = MenuContext(epoch: origin.epoch + 1, pin: origin.pin, connection: origin.connection,
                            session: origin.session, target: origin.target)
        precondition(!cursorKey(.backspace, origin: stale, automatic: true))
        let prior = sending
        sending = true
        precondition(!cursorKey(.left, origin: origin, automatic: true))
        sending = prior
    }

    func runChecks(scene: Bool = false) async {
        let url = URL.documentsDirectory.appending(path: "result")
        func stage(_ value: String) { try! value.write(to: url, atomically: true, encoding: .utf8) }
        func until(ticks: Int = 300, _ predicate: () -> Bool) async {
            for _ in 0..<ticks {
                if predicate() { return }
                try? await Task.sleep(for: .milliseconds(50))
            }
            preconditionFailure("Timed out")
        }
        let overlay = Invite(v: 1, host: "100.70.1.2", port: 443, pin: String(repeating: "a", count: 64),
                             secret: String(repeating: "b", count: 43))
        let v6 = overlay.moved(to: "FD7A:115C:A1E0::1234")!
        precondition(v6.isTailscale && v6.endpoint?.absoluteString == "wss://[FD7A:115C:A1E0::1234]:443/")
        precondition(v6.moved(to: overlay.host) != nil && v6.moved(to: "fd12::2") == nil)
        var lan = overlay
        lan.host = "10.0.1.4"
        precondition(lan.moved(to: "fd12::2") != nil && lan.moved(to: v6.host) == nil)
        for ip in ["::", "::1", "fe80::1%en0", "2001:db8::123", "::ffff:10.0.0.1", "[fd12::1]", "fd12::1/path"] {
            precondition(lan.moved(to: ip) == nil)
        }
        if computers.isEmpty {
            stage("pairing")
            connect(#"TEST_INVITATION"#)
            await until { self.control && self.saved != nil && self.panes.count == 2 }
            if scene {
                // The harness backgrounds the real Console via another simulator app.
                draft = "Orchard"
                let soak = UserDefaults.standard.integer(forKey: "SoakCycles")
                for i in 0..<(soak > 0 ? soak : 9) {
                    if soak > 0 {
                        let before = screen
                        try? await Task.sleep(for: .seconds(8))
                        precondition(screen != before && control)
                    }
                    let previous = socket
                    let initial = screen!
                    frozen = initial
                    await until { self.newOutput }
                    let epoch = menuEpoch
                    stage("cycle" + String(i))
                    let longStay = soak == 0 && i == 8
                    await until(ticks: longStay ? 950 : 300) {
                        self.menuEpoch != epoch && self.control && self.screen != nil
                    }
                    precondition((socket !== previous) == longStay)
                    precondition(draft == "Orchard" && frozen == initial && !missingSession)
                    frozen = nil
                }
                disconnect()
                stage("PASS")
                return
            }
            let prompt = "🎵\n› hello\n  GPT-5 · Studio\n  ? for shortcuts"
            precondition(InputProgram.detect(nil, screen: prompt, cursor: 5) == .codex)
            for hint in ["ssh", "editor", "shell"] {
                precondition(InputProgram.detect(hint, screen: prompt, cursor: 5)?.prefersConversation == false)
            }
            precondition(InputProgram.detect(nil, screen: "❯ hi\n─────\n? for shortcuts", cursor: 2) == .claude)
            precondition(InputProgram.detect(nil, screen: prompt + "\n❯ ", cursor: prompt.utf16.count + 3) == .shell)
            precondition(InputProgram.detect(nil, screen: prompt, cursor: nil) == nil)
            checkCursorEditing()
            checkPaneSignals()
            checkPhotoHistory()
            prefer(saved!.pin)
            groupComputer(saved!, name: "Reading Room")
            precondition(!conversationInput)
            inputProgram = .codex
            precondition(conversationInput && setConversationInput(false, from: menuContext))
            precondition(!conversationInput)
            inputProgram = .claude
            precondition(conversationInput)
            inputProgram = .shell
            precondition(setConversationInput(true, from: menuContext))
            precondition(conversationInput)
            draft = "unfinished"
            // Use the same selection path as a tap on a live waiting pane.
            let index = panes.firstIndex { $0.id != target }!
            let stable = panes[index].id
            let first = target
            beginPeek(panes[index])
            await until { self.peek?.text.contains("Maple") == true }
            precondition(target == first && draft == "unfinished" && !switching)
            endPeek()
            precondition(peek == nil)
            panes[index].state = "waiting"
            let pending = panes[index]
            let origin = menuContext
            panes[index].state = "done"
            chooseReminder(pending, signal: .waiting, from: origin)
            precondition(!switching && target != stable && draft == "unfinished")
            panes[index].state = "waiting"
            chooseReminder(pending, signal: .waiting, from: origin)
            await until { self.target == stable && !self.switching }
            precondition(previousPane?.id == first)
            precondition(!conversationInput && !setConversationInput(true, from: origin))
            precondition(!conversationInput)
            frozen = screen
            scrolled(to: UnitPoint(x: 0.25, y: 0.75), target: target)
            background()
            expireBackground(suspension!)
            precondition(UserDefaults.standard.data(forKey: Self.positionKey) != nil)
            // Validate the original single-record Keychain format after relaunch.
            let legacy = try! JSONEncoder().encode(saved!)
            precondition(SecItemUpdate(PairedComputer.query as CFDictionary,
                                       [kSecValueData as String: legacy] as CFDictionary) == errSecSuccess)
            // The harness terminates the process as soon as it sees this marker.
            precondition(UserDefaults.standard.synchronize())
            stage("paired")
            return
        }
        stage("resume")
        precondition(preferredPin == saved!.pin)
        precondition(computerGroups[saved!.pin] == "Reading Room")
        precondition(lastConnected[saved!.pin] != nil && staleSummary(saved!.pin))
        precondition(summary(for: saved!)?.total == 2)
        startOnce()
        await until { self.control && self.panes.count == 2 }
        precondition(!conversationInput)
        precondition(restoredPane && frozen == screen && readingAnchor == UnitPoint(x: 0.25, y: 0.75))
        precondition(UserDefaults.standard.data(forKey: Self.positionKey) == nil)
        checkpointReading()
        frozen = nil
        restorePosition("different output", session: draftKey!.pane)
        precondition(frozen == nil)
        let moving = panes.first { $0.id != target }!.id
        let priorTarget = target
        precondition(previousPane?.id == moving)
        choose(previousPane!)
        await until { self.target == moving && !self.switching }
        precondition(previousPane?.id == priorTarget)
        precondition(draft == "unfinished" && conversationInput)
        inputProgram = .codex
        precondition(!conversationInput && setConversationInput(true, from: menuContext))
        inputProgram = .shell
        precondition(setConversationInput(false, from: menuContext) && !conversationInput)
        precondition(restoredDraftInfo != nil)
        stage("pending input")
        unconfirmed = Submission(target: target, key: draftKey, execute: false, content: "viola")
        let recovery = recoveryRequest!
        draft = "edited"
        precondition(!restoreSubmission(recovery) && draft == "edited")
        draft = "unfinished"
        precondition(!restoreSubmission(recovery))
        let stale = recoveryRequest!
        unconfirmed = Submission(target: target, key: draftKey, execute: false, content: "flute")
        precondition(!restoreSubmission(stale) && draft == "unfinished")
        precondition(restoreSubmission(recoveryRequest!) && draft == "flute" && !sending)
        unconfirmed = nil
        var phrase = beginDictation()!
        for partial in ["小", "小提", "小提琴", "小提琴练习"] {
            precondition(applyDictation(partial, session: &phrase) && draft == "flute" + partial)
        }
        draft = "flute"
        var speech = beginDictation()!
        precondition(applyDictation(" du", session: &speech))
        precondition(applyDictation(" duet", session: &speech) && draft == "flute duet")
        draft = "solo"
        precondition(!applyDictation(" delayed", session: &speech) && draft == "solo")
        draft = "é"
        var accent = beginDictation()!
        draft = "e\u{301}"
        precondition(!applyDictation(" late", session: &accent) && draft.utf16.count == 2)
        draft = "unfinished"
        let clear = clearRequest!
        draft = "new text"
        confirmDiscard(clear)
        precondition(draft == "new text")
        confirmDiscard(clearRequest!)
        precondition(canUndoClear && draft.isEmpty)
        undoClear()
        precondition(draft == "new text")
        draft = "unfinished"
        let original = target
        let other = panes.first { $0.id != original }!
        let snapshot = screen!
        stage("inline scrollback")
        precondition(canReadHistory)
        readEarlier()
        let firstRequest = historyTicket
        readEarlier()
        precondition(firstRequest != nil && historyTicket == firstRequest && inlineHistory && frozen != nil)
        await until { self.history?.rows.count == 126 }
        precondition(history?.rows.first == "Birch row 122")
        let fixed = frozen
        readEarlier()
        await until { self.history?.rows.count == 246 }
        readEarlier()
        await until { self.history?.before == "" }
        precondition(frozen == fixed && history?.rows.first == "Birch row 0")
        readEarlier()
        precondition(!loadingHistory)
        frozen = nil
        precondition(!inlineHistory && history == nil && historyTicket == nil)
        readEarlier()
        let cancelledPage = historyTicket!
        canReadHistory = false
        receiveHistory(["rows": ["stale"], "before": ""], ticket: cancelledPage)
        readEarlier()
        precondition(!inlineHistory && !loadingHistory && history == nil && historyTicket == nil)
        frozen = nil
        canReadHistory = true
        stage("scrollback")
        precondition(canReadHistory)
        loadHistory()
        let renewedTicket = historyTicket
        recordScreen(snapshot, session: panes.first { $0.id == target }?.session,
                     alternate: "", wheel: false)
        precondition(renewedTicket != nil && historyTicket == renewedTicket && loadingHistory)
        await until { self.history != nil }
        precondition(history?.rows.count == 126)
        stage("history viewport")
        let scene = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first!
        let window = UIWindow(windowScene: scene)
        let reader = UIHostingController(rootView: ScreenSearch(snapshot: "", link: self, historyMode: true, size: 14))
        window.rootViewController = reader
        window.isHidden = false
        func findText(_ view: UIView) -> UITextView? {
            if let text = view as? UITextView { return text }
            for child in view.subviews {
                if let text = findText(child) { return text }
            }
            return nil
        }
        await until { findText(reader.view)?.text == self.history?.text }
        let text = findText(reader.view)!
        try? await Task.sleep(for: .milliseconds(200))
        text.setContentOffset(CGPoint(x: 0, y: 320), animated: false)
        func visibleRow() -> String {
            let pos = text.closestPosition(to: CGPoint(x: 12, y: text.contentOffset.y + 20))!
            let location = text.offset(from: text.beginningOfDocument, to: pos)
            let source = text.text as NSString
            return source.substring(with: source.lineRange(for: NSRange(location: location, length: 0)))
        }
        let row = visibleRow()
        precondition(row.contains("Birch row"))
        loadHistory()
        await until { !self.loadingHistory }
        precondition(history!.rows.count == 246)
        await until { text.text == self.history?.text }
        try? await Task.sleep(for: .milliseconds(200))
        stage("viewport " + row + " vs " + visibleRow())
        precondition(row == visibleRow())
        window.isHidden = true
        window.rootViewController = nil
        stage("caret after keyboard resize")
        let caretSample = String(repeating: "Orchard\n", count: 72)
        let offset = 60 * "Orchard\n".utf16.count
        let terminal = UIHostingController(rootView: TerminalReader(
            screen: caretSample, colors: [], cursor: offset, enabled: false,
            typing: .constant(true), composing: .constant(false), sendText: { _ in }, sendKey: { _ in },
            size: .constant(14), wrap: true, swipe: { _ in }, frozen: .constant(nil),
            restoredAnchor: nil, inspect: { _, _ in }, remember: { _ in }))
        let container = UIViewController()
        window.rootViewController = container
        window.isHidden = false
        container.addChild(terminal)
        container.view.addSubview(terminal.view)
        terminal.didMove(toParent: container)
        func cursorVisible() -> Bool {
            guard let view = findText(terminal.view), view.text == caretSample,
                  let position = view.position(from: view.beginningOfDocument, offset: offset) else { return false }
            let rect = view.convert(view.caretRect(for: position), to: terminal.view)
            return rect.minY >= 0 && rect.maxY <= terminal.view.bounds.height
        }
        for height in [460, 172, 320] {
            terminal.view.frame = CGRect(x: 0, y: 80, width: 320, height: height)
            terminal.view.layoutIfNeeded()
            NotificationCenter.default.post(name: UIResponder.keyboardDidChangeFrameNotification, object: nil)
            await until { cursorVisible() }
        }
        stage("frozen viewport across keyboard resize")
        let pausedAnchor = UnitPoint(x: 0, y: 0.35)
        let paused = UIHostingController(rootView: TerminalReader(
            screen: "fresh", colors: [], cursor: 0, enabled: false,
            typing: .constant(false), composing: .constant(false), sendText: { _ in }, sendKey: { _ in },
            size: .constant(14), wrap: true, swipe: { _ in }, frozen: .constant(caretSample),
            restoredAnchor: pausedAnchor, inspect: { _, _ in }, remember: { _ in }))
        container.addChild(paused)
        paused.view.frame = CGRect(x: 0, y: 80, width: 320, height: 320)
        container.view.addSubview(paused.view)
        paused.didMove(toParent: container)
        func visibleTop() -> CGFloat {
            guard let view = findText(paused.view), view.text == caretSample else { return -1 }
            return -view.convert(.zero as CGPoint, to: paused.view).y
        }
        await until { visibleTop() > 0 }
        try? await Task.sleep(for: .milliseconds(250))
        let beforeResize = visibleTop()
        let expected = (findText(paused.view)!.bounds.height + 30 - 320) * pausedAnchor.y - 15
        stage("restored top \(beforeResize) expected \(expected)")
        precondition(abs(beforeResize - expected) < 4)
        for height in [175, 460, 320] {
            paused.view.frame.size.height = CGFloat(height)
            paused.view.layoutIfNeeded()
            NotificationCenter.default.post(name: UIResponder.keyboardDidChangeFrameNotification, object: nil)
            try? await Task.sleep(for: .milliseconds(180))
            stage("reading top \(beforeResize) now \(visibleTop())")
            precondition(abs(visibleTop() - beforeResize) < 4)
        }
        window.isHidden = true
        window.rootViewController = nil
        stage("thumbnail")
        let renderer = UIGraphicsImageRenderer(size: CGSize(width: 500, height: 250))
        let source = renderer.jpegData(withCompressionQuality: 0.8) { context in
            context.fill(CGRect(x: 0, y: 0, width: 500, height: 250))
        }
        let thumbnail = PhotoEncoder.thumbnail(source, pixels: 228)
        precondition(thumbnail?.width == 228 && thumbnail?.height == 114)
        stage("photo markup export")
        await checkStudioExport()
        await checkDetailedPhoto()
        stage("cancel photo processing")
        let cancelled = Task { @MainActor in try await PhotoEncoder.encode(source) }
        cancelled.cancel()
        do {
            _ = try await cancelled.value
            preconditionFailure("cancelled photo returned data")
        } catch { precondition(error is CancellationError) }
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        let large = UIGraphicsImageRenderer(size: CGSize(width: 4096, height: 3072), format: format)
            .jpegData(withCompressionQuality: 0.8) { context in
                context.fill(CGRect(x: 0, y: 0, width: 4096, height: 3072))
            }
        for _ in 0..<4 {
            let job = Task { try await PhotoEncoder.encode(large) }
            await Task.yield()
            job.cancel()
            do {
                _ = try await job.value
                // Finishing before the cancellation request is also valid.
            } catch { precondition(error is CancellationError) }
        }
        let jpeg = try! await PhotoEncoder.encode(large)
        let encoded = UIImage(data: jpeg)?.cgImage
        precondition(encoded?.width == 2048 && encoded?.height == 1536)
        do {
            _ = try await PhotoEncoder.encode(Data())
            preconditionFailure("invalid image encoded")
        } catch { precondition(!(error is CancellationError)) }
        stage("history limits")
        loadHistory()
        await until { !self.loadingHistory }
        let all = history!
        precondition(all.before.isEmpty && all.rows.first == "Birch row 0")
        let mixed = (0..<2000).map { $0.isMultiple(of: 2) ? "é乐谱👩‍🎤e\u{301}" : "e\u{301}乐谱👩‍🎤é" }
        let concert = History(rows: mixed, commands: [0, 1999], before: "")
        precondition(ScreenSearch.destination(.command, in: concert) == 1999)
        for pattern in [false, true] {
            let hits = ScreenSearch.scan(concert.text, query: "乐谱👩‍🎤", matchCase: true, regex: pattern).hits
            precondition(hits.count == mixed.count)
            let source = concert.text as NSString
            precondition(hits.allSatisfy { source.substring(with: $0) == "乐谱👩‍🎤" })
        }
        stage("Unicode selection after refresh")
        func highlight(_ page: History) -> HighlightedSnapshot {
            let hits = ScreenSearch.scan(page.text, query: "乐谱", matchCase: true, regex: false).hits
            return HighlightedSnapshot(text: page.text, revision: page.revision, size: 14,
                                       ranges: hits, index: hits.count - 1, focus: 1)
        }
        let highlights = UIHostingController(rootView: highlight(concert))
        window.rootViewController = highlights
        window.isHidden = false
        await until { findText(highlights.view)?.text == concert.text }
        let display = findText(highlights.view)!
        let swapped = History(rows: Array(mixed.reversed()), commands: [], before: "")
        precondition(swapped.text == concert.text && swapped.text.utf16.count == concert.text.utf16.count)
        highlights.rootView = highlight(swapped)
        await until { display.text.utf8.elementsEqual(swapped.text.utf8) }
        let last = (swapped.text as NSString).range(of: "乐谱", options: .backwards)
        precondition(display.textStorage.attribute(.backgroundColor, at: last.location, effectiveRange: nil) != nil)
        precondition(display.textStorage.attribute(.backgroundColor, at: NSMaxRange(last), effectiveRange: nil) == nil)
        window.isHidden = true
        window.rootViewController = nil
        precondition(ScreenSearch.destination(.command, in: all) == 200)
        precondition(ScreenSearch.destination(.error, in: all) == 245)
        precondition(ScreenSearch.destination(.prompt, in: all) == 246)
        precondition(ScreenSearch.scan(all.text, query: "Birch row", matchCase: false, regex: false).hits.count == 245)
        precondition(all.output(after: 30).hasPrefix("Birch row 31") && all.output(after: 30).hasSuffix("Birch row 199"))
        precondition(all.output(after: 200).contains("Continue [y/n]"))
        precondition(ScreenSearch.scan(all.text, query: "birch", matchCase: true, regex: false).hits.isEmpty)
        precondition(ScreenSearch.scan(all.text, query: "^birch row [0-9]$", matchCase: false, regex: true).hits.count == 10)
        precondition(!ScreenSearch.scan(all.text, query: "[", matchCase: false, regex: true).error.isEmpty)
        loadHistory(refresh: true)
        precondition(history?.generation == all.generation)
        receiveHistory(["error": "busy"], ticket: historyTicket!)
        precondition(history?.text == all.text && !historyError.isEmpty)
        loadHistory(refresh: true)
        await until { !self.loadingHistory }
        precondition(history?.rows.count == 126 && history?.generation != all.generation)
        historyTicket = "limit"
        replacingHistory = false
        receiveHistory(["rows": Array(repeating: "树🌳", count: 1900), "before": "more",
                        "commands": [0, 26]], ticket: "limit")
        precondition(history?.limited == true && history?.rows.count == 2000 && history?.commands.first == 0)
        resetHistory()
        let output = NSMutableAttributedString(string: "树🌳\nABC")
        TerminalColors.apply([[5, 3, 0xf03030, -1], [Int.max, 9, 0, 0]], source: "树🌳  ABC", to: output)
        precondition(output.attribute(.foregroundColor, at: 4, effectiveRange: nil) != nil)
        stage("output actions")
        let excerpt = ["one", "树🌳", "", "  apple", "last"]
        for span in [OutputSelection.range(1, 3), OutputSelection.range(3, 1)] {
            precondition(OutputSelection.text(excerpt, selected: Set(span)) == "树🌳\n\n  apple")
        }
        precondition(OutputSelection.text(excerpt, selected: [4, 1]) == "树🌳\nlast")
        let links = "https://example.invalid/a, https://example.invalid/b."
        precondition(OutputTargets.links(links).map(\.lastPathComponent) == ["a", "b"])
        precondition(OutputTargets.paths(links).isEmpty)
        let paths = #""C:\Maple Books\Index.txt" '/tmp/Green Apple' ~/Red\ Apple ./src"#
        precondition(OutputTargets.paths(paths) == [#"C:\Maple Books\Index.txt"#, "/tmp/Green Apple", "~/Red Apple", "./src"])
        precondition(ShortcutKey.decode("tab,escape,tab,invalid") == [.tab, .escape])
        precondition(ShortcutKey.decode("").isEmpty)
        stage("wrapped source rows")
        let surface = TerminalSurface.Surface()
        surface.frame = CGRect(x: 0, y: 0, width: 110, height: 420)
        let panel = "\nMaple Grove catalogue\n\nFooter\n"
        for width: CGFloat in [110, 320] {
            surface.frame.size.width = width
            for active in [true, false] {
                surface.render(panel, colors: active ? [[0, 0xffffff], [1, 0xffffff], [2, 0xffffff], [4, 0xffffff]] : [],
                               cursor: panel.utf16.count, size: 14, holdCaret: false, width: width)
                surface.layoutIfNeeded()
                precondition(surface.output.text == panel)
                let context = CGContext(data: nil, width: Int(width), height: 420, bitsPerComponent: 8,
                                        bytesPerRow: Int(width), space: CGColorSpaceCreateDeviceGray(),
                                        bitmapInfo: CGImageAlphaInfo.none.rawValue)!
                context.setFillColor(gray: 0, alpha: 1)
                context.fill(surface.bounds)
                // Match UIKit's top-left origin in the bitmap.
                context.translateBy(x: 0, y: surface.bounds.height)
                context.scaleBy(x: 1, y: -1)
                surface.layer.render(in: context)
                let pixels = context.data!.assumingMemoryBound(to: UInt8.self)
                for index in [0, 1, 20, 23, 24, panel.utf16.count] {
                    let position = surface.output.position(from: surface.output.beginningOfDocument, offset: index)!
                    let y = Int(surface.output.caretRect(for: position).midY)
                    precondition((pixels[(y + 1) * Int(width) - 2] > 200) == (active && index != 24))
                }
            }
        }
        surface.frame.size.width = 110
        surface.render("树🌳换行测试 Maple Grove\nError /tmp/book.txt", cursor: nil,
                       size: 14, holdCaret: false, width: 110)
        surface.layoutIfNeeded()
        let line = surface.output.position(from: surface.output.beginningOfDocument,
                                           offset: "树🌳换行测试 Maple Grove\n".utf16.count)!
        let caret = surface.output.caretRect(for: line)
        precondition(surface.sourceRow(at: CGPoint(x: 3, y: caret.midY)) == 1)
        stage("terminal cell alignment")
        let rule = "  ──────────  ──────────"
        let labels = ["  abcdefgh    ", "  星云绘本    ", "  ✅测试ab    ", "  e\u{301}de👩‍💻你a    "]
        let table = (["Orchard", rule] + labels.map { $0 + "B" } + [rule, "Notes"]).joined(separator: "\n")
        for size: CGFloat in [11, 14, 18] {
            for width: CGFloat? in [190 * size / 14, 460, nil] {
                surface.frame.size.width = width ?? 600
                surface.render(table, cursor: table.utf16.count, size: size, holdCaret: false, width: width)
                surface.layoutIfNeeded()
                precondition(surface.output.text == table)
                let storage = surface.output.textStorage
                for i in [0, storage.length - 1] {
                    precondition((storage.attribute(.font, at: i, effectiveRange: nil) as? UIFont)?.pointSize == size)
                }
                let layout = surface.output.layoutManager
                layout.ensureLayout(for: surface.output.textContainer)
                var lines = 0
                layout.enumerateLineFragments(forGlyphRange: NSRange(location: 0, length: layout.numberOfGlyphs)) {
                    _, _, _, _, _ in lines += 1
                }
                precondition(lines == 8)
                let positions = labels.map { label -> CGFloat in
                    let index = NSMaxRange((table as NSString).range(of: label))
                    let pos = surface.output.position(from: surface.output.beginningOfDocument, offset: index)!
                    return surface.output.caretRect(for: pos).minX
                }
                precondition(positions.max()! - positions.min()! < 0.6)
            }
        }
        stage("mixed punctuation in three-column tables")
        checkTableColumns(surface)
        stage("natural prose and structured output")
        let sentence = String(repeating: "春日花园", count: 6) + "。"
        for available: CGFloat in [365, 290, 145, 365] {
            surface.frame.size.width = available
            surface.render(sentence, cursor: 10, size: 12, holdCaret: false, width: available)
            surface.layoutIfNeeded()
            let view = surface.output
            func position(_ index: Int) -> CGRect {
                view.caretRect(for: view.position(from: view.beginningOfDocument, offset: index)!)
            }
            precondition(view.text == sentence && view.textStorage.attribute(.kern, at: 0, effectiveRange: nil) == nil)
            precondition(position(10).minX < 125)
            precondition(position(23).minY == position(24).minY)
            if available == 365 { precondition(position(0).minY == position(24).minY) }
        }
        let samples = ["  书架说明。", "  • 这里有 Emoji ✅。", "", "```", "苹果", "```",
                       "书刊    a", "abcd    b", "├── 绘本", "let title = 不变", "  继续阅读。"]
        let sampleText = samples.joined(separator: "\n")
        for available: CGFloat? in [365, nil] {
            surface.frame.size.width = available ?? 600
            surface.render(sampleText, colors: [[2, 2, 0xffcc00, -1]], cursor: sampleText.utf16.count,
                           size: 12, holdCaret: false, width: available)
            surface.layoutIfNeeded()
            let storage = surface.output.textStorage
            precondition(storage.string == sampleText)
            for word in ["书架", "这里", "继续"] {
                let start = (sampleText as NSString).range(of: word).location
                precondition(storage.attribute(.kern, at: start, effectiveRange: nil) == nil)
            }
            for word in ["苹果", "书刊", "绘本", "不变"] {
                let start = (sampleText as NSString).range(of: word).location
                precondition(storage.attribute(.kern, at: start, effectiveRange: nil) != nil)
            }
        }
        stage("long press after list reflow")
        let listing = "maple    birch    cedar\npeach    olive    lemon\nnext"
        for available: CGFloat in [110, 400, 70] {
            surface.frame.size.width = available
            surface.render(listing, cursor: listing.utf16.count, size: 12, holdCaret: false, width: available)
            surface.layoutIfNeeded()
            let view = surface.output
            if available < 400 { precondition(view.text.components(separatedBy: "\n").count > 3) }
            for (i, name) in ["maple", "birch", "cedar", "peach", "olive", "lemon", "next"].enumerated() {
                let index = (view.text as NSString).range(of: name).location + 1
                let pos = view.position(from: view.beginningOfDocument, offset: index)!
                let rect = view.caretRect(for: pos)
                precondition(surface.sourceRow(at: CGPoint(x: rect.minX, y: rect.midY)) == i / 3)
            }
        }
        stage("prose equations and paths")
        for value in ["总数 = 苹果加梨。", "https://example.invalid/garden/oranges", "/garden/fruits/pear.txt"] {
            surface.frame.size.width = 130
            surface.render(value, cursor: nil, size: 12, holdCaret: false, width: 130)
            surface.layoutIfNeeded()
            let storage = surface.output.textStorage
            precondition(storage.string == value && storage.attribute(.kern, at: 0, effectiveRange: nil) == nil)
            let paragraph = storage.attribute(.paragraphStyle, at: 0, effectiveRange: nil) as? NSParagraphStyle
            precondition(paragraph?.lineBreakMode == .byWordWrapping)
        }
        stage("table padding before font reduction")
        surface.frame.size.width = 200
        surface.render(table, cursor: nil, size: 14, holdCaret: false, width: 200)
        surface.layoutIfNeeded()
        let firstLabel = (table as NSString).range(of: "星云").location
        precondition((surface.output.textStorage.attribute(.font, at: firstLabel, effectiveRange: nil) as? UIFont)?.pointSize == 14)
        stage("padded two-column table")
        checkPaddedTable(surface)
        stage("narrow reader")
        checkNarrowReader(surface)
        stage("read only and preview")
        readOnly = true
        key("return")
        type("blocked", to: target)
        submit()
        precondition(!control && !sending && keystrokes.isEmpty)
        precondition(Link().readOnly)
        readOnly = false
        precondition(rxBytes > 0 && txBytes > 0)
        draft = ""
        stage("paste during busy input")
        let keyboard = TerminalKeyboard()
        var keys: [String] = []
        keyboard.sendKey = { keys.append($0) }
        var committed: [String] = []
        keyboard.sendText = { committed.append($0) }
        stage("keyboard dictation first character")
        var dictating = true
        keyboard.expectsDictation = { dictating }
        keyboard.insertText("花")
        precondition(keyboard.text == "花" && committed.isEmpty)
        keyboard.insertText("元")
        keyboard.selectedRange = NSRange(location: 1, length: 1)
        keyboard.insertText("园")
        try? await Task.sleep(for: .milliseconds(450))
        precondition(keyboard.text == "花园" && committed.isEmpty && keys.isEmpty)
        dictating = false
        await until(ticks: 10) { committed == ["花园"] }
        precondition(keyboard.text.isEmpty && keys.isEmpty)
        committed.removeAll()
        dictating = true
        keyboard.insertText("苗")
        keyboard.textViewDidEndEditing(keyboard)
        dictating = false
        try? await Task.sleep(for: .milliseconds(400))
        precondition(keyboard.text.isEmpty && committed.isEmpty && keys.isEmpty)
        stage("keyboard dictation return")
        dictating = true
        keyboard.insertText("新叶")
        dictating = false
        keyboard.insertText("\n")
        precondition(committed == ["新叶"] && keys.isEmpty)
        try? await Task.sleep(for: .milliseconds(400))
        precondition(committed == ["新叶"] && keys.isEmpty)
        committed.removeAll()
        stage("dictation with extra line breaks")
        for (spoken, expected) in [("新叶\n", "新叶"), ("\r\n春风\r\n", "春风"),
                                   ("花\n园", "花\n园"), ("长廊  ", "长廊  "), ("\n", "")] {
            dictating = true
            keyboard.insertText(spoken)
            dictating = false
            keyboard.insertText("\n")
            precondition(committed == (expected.isEmpty ? [] : [expected]) && keys.isEmpty)
            committed.removeAll()
        }
        stage("keyboard composition")
        keyboard.setMarkedText("pin", selectedRange: NSRange(location: 3, length: 0))
        precondition(keyboard.markedTextRange != nil && committed.isEmpty && keys.isEmpty)
        keyboard.insertText("拼")
        precondition(committed == ["拼"] && keys.isEmpty && draft.isEmpty)
        keyboard.sendText = { self.type($0, to: self.target) }
        keyboard.text = "\n"
        keyboard.textViewDidChange(keyboard)
        precondition(keys.isEmpty && !sending && draft.isEmpty)
        keyboard.insertText("\n")
        precondition(keys == ["return"])
        stage("ordinary paste still needs confirmation")
        keyboard.insertText("garden\n")
        precondition(resendRequest?.execute == false && draft == "garden\n" && !sending)
        draft = ""
        sending = true
        type("first\nsecond", to: target)
        sending = false
        precondition(canRecoverPaste && draft.isEmpty && keystrokes.isEmpty)
        recoverPaste()
        precondition(draft == "first\nsecond" && !sending && resendRequest == nil)
        draft = ""
        type(String(repeating: "a", count: 301), to: target)
        precondition(resendRequest?.execute == false && !sending)
        type("one\ntwo", to: target)
        precondition(draft.count == 301 && canRecoverPaste)
        discardPaste()
        precondition(!canRecoverPaste && canUndoRemoval(on: composerDestination!.computer))
        undoRemoval(on: "unknown")
        precondition(!canRecoverPaste)
        undoRemoval(on: composerDestination!.computer)
        precondition(canRecoverPaste)
        discardPaste()
        draft = "one\ntwo"
        submit()
        precondition(resendRequest?.uncertain == false && !sending)
        precondition(resendRequest!.preview.hasPrefix("2 行"))
        let stalePreview = resendRequest!
        let staleRemoval = clearRequest!
        draft = "edited"
        draft = stalePreview.content
        confirmDiscard(staleRemoval)
        precondition(draft == stalePreview.content)
        confirmResend(stalePreview)
        submitMenu(draft, to: composerDestination, revision: staleRemoval.revision, execute: true, retry: false)
        precondition(!sending && resendRequest == nil)
        submitMenu(draft, to: composerDestination, revision: draftRevision, execute: false, retry: false)
        precondition(!sending && resendRequest?.execute == false)
        draft = "unfinished"
        confirmResend(stalePreview)
        precondition(resendRequest == nil && !sending)
        toggleGroup("all", mode: "all")
        precondition(foldedGroup("all", mode: "all"))
        toggleGroup("all", mode: "all")
        precondition(PaneFilter.running.includes("output") && !PaneFilter.failed.includes("waiting"))
        stage("stale deletion")
        let revisionKey = DraftKey(computer: "Orchard", pane: "calendar", persistent: true)
        try! DraftStore.write("peach", key: revisionKey, project: "Garden")
        let oldRevision = try! DraftStore.list(revisionKey.computer).entries.first!
        try! DraftStore.write("peach", key: revisionKey, project: "Garden", uncertain: true,
                              stage: PendingStage.returned.rawValue)
        let rejectedStaleDelete = (try? DraftStore.delete(oldRevision)) == nil
        let latestRevision = try! DraftStore.load(revisionKey)
        precondition(rejectedStaleDelete && latestRevision?.stage == PendingStage.returned.rawValue)
        let updated = try! DraftStore.list(revisionKey.computer).entries.first!
        try! DraftStore.delete(updated)
        let deleted = try! DraftStore.load(revisionKey)
        precondition(deleted == nil)
        stage("rejected photo")
        let photo = Data("Maple".utf8)
        let pickerSource = composerContext!
        pasteSelection([photo], from: pickerSource)
        await until { !self.sending }
        precondition(!sentImage && retryPhoto == photo && pastedPhotos.isEmpty)
        type("Maple\nNotes", to: target)
        let originKey = draftKey!
        choose(other)
        await until { self.target == other.id && !self.switching }
        stage("stale claim leaves the draft untouched")
        let staleAction = inputAction
        draft = "sprout"
        submit(execute: false)
        await until { !self.sending && self.inputAction != staleAction }
        precondition(draft == "sprout" && inputBusy && !error.isEmpty)
        submit(execute: false)
        await until { !self.sending && self.inputState == .mine && self.inputAction != nil }
        precondition(draft.isEmpty && error.isEmpty)
        changeInput(inputAction!)
        await until { !self.sending && self.inputState == .released }
        stage("first keystroke claims a released line")
        precondition(inputBusy && !inputBlocked && !sending)
        type("m", to: target)
        type("aple", to: target)
        typeKey("return", to: target)
        await until { !self.sending && !self.inputBusy && self.inputState == .idle }
        precondition(error.isEmpty && keystrokes.isEmpty)
        stage("alternate screen")
        precondition(canScrollApplication && self.samples.count == 1)
        readEarlier()
        precondition(remoteScrolling && replay.isEmpty && loadingHistory)
        readEarlier() // Don't double-send while the first request is pending.
        await until { !self.loadingHistory && self.screen?.contains("Maple earlier") == true }
        precondition(remoteScrolling && historyError.isEmpty)
        readNewer()
        await until { !self.loadingHistory && self.screen?.contains("Maple current") == true }
        precondition(frozen == nil && !remoteScrolling && replay.isEmpty)
        readEarlier()
        await until { !self.loadingHistory && self.screen?.contains("Maple earlier") == true }
        returnToBottom()
        await until { self.frozen == nil && self.screen?.contains("Maple current") == true }
        stage("wheel reversal before acknowledgement")
        for _ in 0..<8 {
            readEarlier()
            readNewer()
            await until { !self.loadingHistory }
            precondition(!remoteScrolling && frozen == nil && historyError.isEmpty)
        }
        stage("release cancels pending drag")
        dragWheel(up: true)
        dragWheel(up: true)
        cancelDragWheel()
        await until { !self.loadingHistory }
        precondition(wheelDepth == 1 && historyError.isEmpty)
        readNewer()
        await until { !self.loadingHistory && !self.remoteScrolling }
        stage("continuous drag coalesces to one pending step")
        for _ in 0..<5 { dragWheel(up: true) }
        await until { !self.loadingHistory && self.screen?.contains("Maple oldest") == true }
        precondition(wheelDepth == 2 && historyError.isEmpty)
        for _ in 0..<5 { dragWheel(up: false) }
        await until { !self.loadingHistory && !self.remoteScrolling }
        precondition(frozen == nil && historyError.isEmpty)
        stage("mouse click in live scroll mode")
        readEarlier()
        await until { !self.loadingHistory && self.screen?.contains("Maple earlier") == true }
        let mouseScreen = screen!
        surface.frame = CGRect(x: 0, y: 0, width: 300, height: 200)
        surface.render(mouseScreen, cursor: nil, size: 14, holdCaret: false, width: 300)
        surface.layoutIfNeeded()
        let mouseLayout = surface.output.layoutManager
        let glyph = mouseLayout.glyphIndexForCharacter(at: 6)
        let box = mouseLayout.boundingRect(forGlyphRange: NSRange(location: glyph, length: 1),
                                           in: surface.output.textContainer)
        let mousePoint = CGPoint(x: box.midX, y: box.midY)
        let hit = surface.mouseHit(at: mousePoint, screen: mouseScreen)!
        precondition(hit.row == 0 && hit.offset == 6)
        precondition(surface.mouseHit(at: mousePoint, screen: "Changed") == nil)
        precondition(surface.mouseHit(at: CGPoint(x: 280, y: box.midY), screen: mouseScreen) == nil)
        let scope = mouseScope!
        click(hit, scope: "old", origin: menuContext)
        precondition(pendingClick == nil)
        click(hit, scope: scope, origin: menuContext)
        precondition(pendingClick != nil)
        await until { self.pendingClick == nil && !self.remoteScrolling && self.screen?.contains("Maple current") == true }
        frozen = screen
        click(hit, scope: scope, origin: menuContext)
        precondition(pendingClick == nil)
        frozen = nil
        readOnly = true
        self.samples = ["First", "Second"]
        readEarlier()
        await until { !self.loadingHistory }
        precondition(replayIndex == 1 && replay[replayIndex] == "Second")
        readEarlier()
        precondition(replayIndex == 0 && !loadingHistory && !remoteScrolling)
        readNewer()
        precondition(replayIndex == 1)
        canReadHistory = false
        precondition(self.samples.isEmpty && replay.isEmpty && !canScrollApplication)
        readOnly = false
        frozen = nil
        draft = "existing"
        type("Cedar\nNotes", to: target)
        pasteSelection([photo], from: pickerSource) { preconditionFailure("stale photo queued") }
        precondition(!sending && currentBatch == nil)
        let staleStudio = PhotoStudio.Request(origin: pickerSource, camera: false, destination: "Maple")
        precondition(!staleStudio.matches(composerContext!))
        var enqueued = 0
        pasteSelection([photo, photo, photo], from: composerContext!) {
            precondition(self.currentBatch?.remaining.count == 3)
            enqueued += 1
        }
        precondition(enqueued == 1)
        await until { !self.sending }
        precondition(currentBatch?.completed == 1 && currentBatch?.remaining.count == 2)
        precondition(pastedPhotos.map(\.data) == [photo])
        precondition(batches[originKey]?.remaining == [photo] && batches.count == 2 && pastes.count == 2)
        recoverPaste()
        precondition(draft == "existing")
        draft = ""
        recoverPaste()
        precondition(draft == "Cedar\nNotes")
        draft = ""
        precondition(recentPanes.first?.id == original)
        precondition(adjacentPane(CGSize(width: 90, height: 2), recent: true) == original)
        precondition(adjacentPane(CGSize(width: -90, height: 90), recent: true) == nil)
        let firstPane = recentPanes.first!
        togglePin(firstPane)
        precondition(pinned(firstPane) && matchingPanes("").first?.id == original)
        togglePin(firstPane)
        rename(firstPane, to: "Mint")
        rename(other, to: "Mint")
        precondition(paneTitle(firstPane) != paneTitle(other))
        let titles = paneTitles
        precondition(panes.allSatisfy { titles.title($0) == paneTitle($0) })
        checkPickerNames()
        let concertWindow = "Live rehearsal-evening-suite"
        let track = Pane(session: "solo", id: "a", name: concertWindow + " · Solo-evening-suite · 1",
                         window: concertWindow, project: "evening-suite")
        let duet = Pane(session: "duet", id: "b", name: concertWindow + " · Solo-evening-suite · 2",
                          window: concertWindow, project: "evening-suite")
        let plain = Pane(session: "plain", id: "c", name: "Solo")
        let compact = PaneTitles([track, duet, plain], aliases: [:])
        precondition(compact.listTitle(track) == "Solo #1" && compact.listTitle(plain) == "Solo #2")
        precondition(compact.listTitle(duet) == "Solo · 2")
        precondition(PaneTitles([track], aliases: ["solo": "Intro"]).listTitle(track) == "Intro")
        precondition(Pane(session: "custom", id: "d", name: "Act · I", window: "Act").listName == "Act · I")
        let many = (0..<256).map { Pane(session: String($0), id: String($0), name: "Flute") }
        let numbered = PaneTitles(many, aliases: ["1": "Viola"])
        precondition(numbered.title(many[1]) == "Viola" && numbered.needsContext(many[1]))
        precondition(numbered.title(many[255]) == "Flute #255")
        rename(firstPane, to: "")
        rename(other, to: "")
        submitMenu("stale", to: originKey, revision: draftRevision, execute: true, retry: false)
        precondition(!sending)
        let retryToken = currentBatch!.tokens[1]
        discardPhoto()
        precondition(currentBatch == nil)
        undoRemoval(on: composerDestination!.computer)
        precondition(currentBatch!.tokens[1] == retryToken)
        sendPhotos(currentBatch!.remaining, to: target, key: composerDestination!, oneOnly: true)
        await until { !self.sending }
        precondition(!sentImage && currentBatch?.completed == 2)
        sendPhotos(currentBatch!.remaining, to: target, key: composerDestination!)
        await until { !self.sending }
        precondition(sentImage && batches[originKey] != nil && batches.count == 1)
        precondition(Set(pastedPhotos.map(\.id)).count == 3 && pastedPhotos[1].id == retryToken)
        sendPhotos([photo, photo, photo], to: target, key: composerDestination!)
        stage("photo controls while sending")
        precondition(canPausePhotos && composerDestination == nil && currentBatch?.remaining.count == 3)
        discardPhoto()
        precondition(canPausePhotos)
        pausePhotos()
        await until { !self.sending }
        precondition(currentBatch?.completed == 1)
        sendPhotos(currentBatch!.remaining, to: target, key: composerDestination!)
        precondition(canPausePhotos && currentBatch?.remaining.count == 2)
        pausePhotos(cancelRemaining: true)
        await until { !self.sending }
        precondition(currentBatch == nil && !sentImage && !canPausePhotos)
        undoRemoval(on: composerDestination!.computer)
        precondition(currentBatch?.completed == 2 && currentBatch?.remaining == [photo])
        discardPhoto()
        let selection = composerContext!
        precondition(acceptsSelection(selection))
        acceptsPhotos = false
        precondition(!acceptsSelection(selection))
        acceptsPhotos = true
        var oldSpeech = beginDictation()!
        let previousMenu = menuContext
        precondition(acceptsMenu(previousMenu))
        select(original)
        await until { self.target == original && !self.switching }
        precondition(!acceptsMenu(previousMenu) && !sending && pastedPhotos.isEmpty)
        precondition(!acceptsSelection(selection))
        precondition(!applyDictation(" delayed", session: &oldSpeech) && draft == "unfinished")
        precondition(!acceptsPane(Pane(session: "retired", id: target, name: "Retired"), from: menuContext))
        precondition(canRecoverPaste && draft == "unfinished")
        discardPaste()
        sentImage = false
        stage("reading")
        frozen = snapshot
        let point = UnitPoint(x: 0, y: 0.4)
        scrolled(to: point, target: target)
        type("blocked", to: target)
        key("return")
        submit()
        precondition(!sending && keystrokes.isEmpty)
        await until { self.newOutput }
        let firstUpdate = latestScreen
        await until { self.latestScreen != firstUpdate }
        precondition(frozen == snapshot && latestScreen != snapshot)
        choose(other)
        await until { self.target == other.id && !self.switching }
        precondition(frozen == nil && draft.isEmpty && retryPhoto == nil)
        let previousPane = panes.first { $0.id == original }!
        precondition(outputMatch(previousPane, query: "Birch") != nil)
        precondition(outputMatch(previousPane, query: "Maple") == nil)
        precondition(matchingPanes("Birch").contains { $0.id == original })
        select(original)
        await until { self.target == original && !self.switching }
        precondition(frozen == snapshot && readingAnchor == point && draft == "unfinished")
        let latest = latestScreen
        frozen = nil
        precondition(!newOutput && screen == latest && screen != snapshot)
        stage("foreground recovery")
        let studio = PhotoStudio.Request(origin: composerContext!, camera: true, destination: "Maple")
        for _ in 0..<5 {
            frozen = screen
            let pause = frozen
            scrolled(to: point, target: original)
            await until { self.newOutput }
            let previous = socket
            background()
            precondition(screen != nil && frozen == pause && !control)
            foreground()
            await until { self.control && self.socket === previous }
            precondition(frozen == pause && readingAnchor == point && draft == "unfinished")
            precondition(studio.origin != composerContext && studio.matches(composerContext!))
            background()
            suspension = .parked(.now.advanced(by: .seconds(-31)))
            foreground()
            precondition(reconnectPreview == pause.map { String($0.suffix(6000)) } && !control)
            await until { self.control && self.target == original }
            precondition(socket !== previous && draft == "unfinished" && restoredPane && frozen == pause && readingAnchor == point)
            precondition(studio.matches(composerContext!))
            frozen = nil
        }
        precondition(retryPhoto == photo && !sentImage)
        sendPhotos([photo], to: target, key: composerDestination!)
        await until { self.sentImage && !self.sending }
        precondition(retryPhoto == nil)
        precondition(pastedPhotos.map(\.data) == [photo])
        stage("speech after photo")
        await checkSpeechAfterPhoto()
        let prior = composerContext!
        var interruptedSpeech = beginDictation()!
        background()
        foreground()
        await until { self.control && self.target == original }
        precondition(composerDestination == prior.key && !acceptsSelection(prior))
        precondition(!applyDictation(" after reconnect", session: &interruptedSpeech) && draft == "unfinished")
        stage("heartbeat timing excludes UI queue delay")
        await until { self.pingStarted == nil }
        let received = ContinuousClock.now.advanced(by: .milliseconds(-1100))
        let sent = received.advanced(by: .milliseconds(-42))
        pingStarted = sent
        receivedPong(at: sent.advanced(by: .milliseconds(-1)))
        precondition(pingStarted == sent)
        receivedPong(at: received)
        precondition(latency == 42 && heartbeats.samples.last == 42 && !slowResponse)
        precondition(heartbeatDeliveryMS >= 1100 && pingStarted == nil)
        stage("lost heartbeat and route change")
        let ws = socket!
        pingStarted = ContinuousClock.now.advanced(by: .seconds(-6))
        ping(ws)
        precondition(slowResponse && pingStarted!.duration(to: .now) < .seconds(1))
        await until { self.pingStarted == nil }
        routeChanged(ws, reachable: false)
        routeChanged(ws, reachable: true)
        await until { self.pingStarted == nil }
        precondition(socket === ws && connectionEvents.contains { $0.detail == "进入后台" })
        stage("connection log")
        let traceID = connectionID!
        precondition(connectionReport.contains(traceID))
        connectionTimeout()
        precondition(incidents.first?.cause == .timeout)
        retryRouteChanged(reachable: false)
        retryRouteChanged(reachable: true)
        await until { self.control && self.incidents.first?.seconds != nil }
        precondition(draft == "unfinished")
        precondition(incidents.first?.retries == 1)
        precondition(incidents.first?.connectionID == traceID && connectionID != traceID)
        let report = connectionReport
        for value in [saved!.pin, saved!.secret, saved!.host, "unfinished", "Birch", original] {
            precondition(!report.contains(value))
        }
        let pin = saved!.pin
        disconnect()
        stage("missing process")
        UserDefaults.standard.set("ended", forKey: "lastPane." + pin)
        reconnect()
        await until { self.missingSession && !self.panes.isEmpty }
        precondition(waitingForTerminal && !control)
        key("return")
        precondition(!sending)
        select(original)
        await until { self.control && self.target == original }
        precondition(!missingSession && draft == "unfinished")
        stage("multiple computers")
        let shortcut = shortcut(for: panes.first { $0.id == original }!)!
        toggleShortcut(shortcut)
        precondition(projectLinks.contains(shortcut))
        disconnect()
        connect(#"OTHER_INVITATION"#)
        await until { self.control && self.computers.count == 2 }
        let second = saved!
        precondition(second.pin != pin && draft.isEmpty)
        moveComputers(from: IndexSet(integer: 0), to: 2)
        precondition(orderedComputers.first?.pin == pin && saved?.pin == second.pin && preferredPin == pin)
        setFontSize(21)
        let secondShortcut = self.shortcut(for: panes.first!)!
        toggleShortcut(secondShortcut)
        moveProjects(from: IndexSet(integer: 0), to: 2)
        precondition(projectLinks == [shortcut, secondShortcut])
        toggleShortcut(secondShortcut)
        let secondSocket = socket
        refreshComputers()
        await until { !self.searching }
        precondition(summary(for: computers.first { $0.pin == pin }!)?.total == 2)
        precondition(socket === secondSocket && control && summary(for: second)?.total == 2)
        precondition(summaryDates[pin] != nil && summaryDates[second.pin] == nil)
        stage("diagnose without replacement")
        checkConnection()
        await until { !self.checking }
        precondition(checkResult.contains("授权正常") && socket === secondSocket && control)
        checkConnection()
        cancelCheck()
        precondition(!checking && checkResult.isEmpty)
        stage("bounded discovery")
        let offline = (1...5).map { n in
            Invite(v: 1, host: "127.0.0.1", port: 1, pin: String(repeating: String(n), count: 64),
                   secret: String(repeating: "x", count: 43))
        }
        let reachable = computers.first { $0.pin == pin }!
        var discovered = false
        let scan = ComputerDiscovery(offline + [reachable]) { found, _ in discovered = found[pin] != nil }
        scan.begin()
        precondition(scan.activeProbeCount == 4)
        await until { discovered }
        scan.cancel()
        precondition(scan.activeProbeCount == 0 && socket === secondSocket)
        stage("attention ranking")
        let ranking = Link()
        ranking.computers = [second] + offline
        for index in 0..<4 {
            let peer = offline[index]
            if index != 0 { ranking.online[peer.pin] = peer }
            let counts = PaneCounts(total: 2, waiting: index == 0 || index == 3 ? 1 : 0,
                                    running: 0, failed: index == 2 ? 1 : 0)
            ranking.updateSummary(peer.pin, counts: counts)
        }
        precondition(ranking.attentionComputers.map(\.pin) == [3, 2, 1, 0, 4].map { offline[$0].pin })
        precondition(Set(offline.map(ranking.computerName)).count == offline.count)
        precondition(ranking.attentionSummary(at: Date().addingTimeInterval(90)).contains("待操作 0 · 失败 0"))
        for item in offline { ranking.snapshots[item.pin] = nil }
        stage("stored computer information")
        groupComputer(reachable, name: "  Library  ")
        let restored = Link()
        precondition(restored.computerGroups[pin] == "Library" && restored.lastConnected[pin] != nil)
        precondition(restored.staleSummary(pin) && restored.summary(for: reachable)?.total == 2)
        groupComputer(reachable, name: "")
        precondition(computerGroups[pin] == nil)
        stage("offline summary and recovery")
        let cached = summaryDates[pin]
        precondition(!staleSummary(pin, at: cached!.addingTimeInterval(74)))
        precondition(staleSummary(pin, at: cached!.addingTimeInterval(75)))
        precondition(summaryAge(cached!, now: cached!.addingTimeInterval(122)) == "2 分钟前")
        online[pin] = nil
        for _ in 0..<5 { updateSummary(pin, counts: nil) }
        precondition(staleSummary(pin) && summaryDates[pin] == cached && refreshMisses[pin] == 4)
        precondition(summary(for: computers.first { $0.pin == pin }!)?.total == 2)
        pollComputers()
        precondition(!searching)
        for _ in 0..<5 {
            refreshComputers()
            await until { !self.searching }
            precondition(!staleSummary(pin) && nextProbe[pin] == nil && socket === secondSocket)
        }
        let secondSnapshot = screen!
        frozen = secondSnapshot
        scrolled(to: point, target: target)
        openProject(shortcut)
        await until { self.control && self.projectFilter == shortcut }
        precondition(activePin == pin && target == original && draft == "unfinished")
        precondition(matchingPanes("").map(\.id) == [original])
        precondition(fontSize(default: 14) == 14)
        setFontSize(15)
        clearProjectFilter()
        toggleShortcut(shortcut)
        precondition(projectLinks.isEmpty && matchingPanes("").count == 2)
        switchComputer(second.pin)
        await until { self.control && self.activePin == second.pin }
        precondition(frozen == secondSnapshot && readingAnchor == point && draft.isEmpty)
        frozen = nil
        stage("rapid switching")
        for _ in 0..<4 {
            for id in [pin, second.pin] {
                switchComputer(id)
                await until { self.activePin == id && self.control }
                precondition(fontSize(default: 14) == (id == pin ? 15 : 21))
                let previous = target
                let otherPane = panes.first { $0.id != previous }!
                choose(otherPane)
                await until { self.target == otherPane.id && !self.switching }
                select(previous)
                await until { self.target == previous && !self.switching }
                precondition(draft == (id == pin ? "unfinished" : ""))
            }
        }
        stage("lost text and return confirmations")
        for sample in ["first sample", "second sample"] {
            draft = sample
            let beforeDisconnect = clearRequest!
            submit()
            await until { self.screen == nil }
            precondition(!autoRetry && !sending)
            reconnect()
            await until { self.control }
            confirmDiscard(beforeDisconnect)
            precondition(draft == sample)
            let savedStage = try! DraftStore.load(draftKey!)?.stage
            precondition(savedStage == (sample == "first sample" ? PendingStage.text.rawValue : PendingStage.returned.rawValue))
            stages.removeAll()
            unconfirmed = nil
            _ = try! storedDraft(draftKey!)
            precondition(uncertainNotice?.contains(sample == "first sample" ? "文字未确认" : "回车未确认") == true)
            submit()
            precondition(resendRequest != nil && !sending)
            resendRequest = nil
        }
        stage("background recovery guards")
        frozen = screen
        scrolled(to: point, target: target)
        background()
        suspension = .parked(.now.advanced(by: .seconds(-1900)))
        foreground()
        precondition(UserDefaults.standard.data(forKey: Self.positionKey) == nil)
        precondition(reconnectPreview == nil && !bookmarks.contains { $0.key == draftKey })
        await until { self.control }
        precondition(frozen == nil)
        background()
        let parked = suspension!
        let budget = backgroundTask
        background()
        precondition(suspension == parked && backgroundTask == budget && !control)
        foreground()
        precondition(backgroundTask == .invalid)
        key("return")
        precondition(!sending)
        background() // invalidate the previous pong before it arrives
        let next = suspension!
        expireBackground(parked)
        precondition(connected && suspension == next)
        expireBackground(next)
        precondition(parkedPreview != nil && reconnectPreview == nil)
        precondition(!connected && backgroundTask == .invalid && resumeOnActive != nil)
        foreground()
        await until { self.control }
        background()
        lost("background transport closed")
        precondition(!connected && retry == nil && resumeOnActive != nil && backgroundTask == .invalid)
        foreground()
        await until { self.control }
        background()
        foreground()
        disconnect()
        foreground()
        try? await Task.sleep(for: .milliseconds(150))
        precondition(socket == nil && !searching && !autoRetry && suspension == nil)
        precondition(parkedPreview == nil && reconnectPreview == nil)
        reconnect()
        await until { self.control }
        sending = true
        background()
        foreground()
        precondition(!connected && !autoRetry && !searching && !sending && !draft.isEmpty)
        reconnect()
        await until { self.control }
        background()
        endShare("revoked")
        foreground()
        precondition(socket == nil && !searching && !autoRetry && issue == .pairing && backgroundTask == .invalid)
        for _ in 0..<10 { record(.network) }
        precondition(incidents.count == 8)
        clearIncidents()
        precondition(incidents.isEmpty && connectionEvents.isEmpty)
        disconnect()
        stage("PASS")
    }
}
