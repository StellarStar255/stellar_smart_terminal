"""Shared Qt block and table layout for preview and standalone exports."""
import re

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import (QColor, QFont, QFontMetrics, QTextBlockFormat, QTextCharFormat,
                         QTextCursor, QTextFormat, QTextFrameFormat, QTextImageFormat,
                         QTextLength, QTextTable)
from content_fonts import default_editor_font
from editor_highlighting import readable_color, code_background
from markdown_browser import PAD, FENCE_LINE, mixed_offsets
import markdown_source
from markdown_source import IMAGE_TAG, fenced_sections, image_attributes
from utils import plain_url_spans, utf16_length


def image_width_limit(block, width, padding):
    """Reserve adjacent columns when images are measured before table layout."""
    table = QTextCursor(block).currentTable()
    if table is None:
        return width
    return max(1., width / table.columns() - 2 * padding - 3)


class MarkdownLayoutMixin:
    def export_text(self):
        return self.editor.toPlainText()

    def code_font(self):
        return self.editor.font()

    @staticmethod
    def _apply_image_widths(doc):
        changes = []
        block = doc.begin()
        while block.isValid():
            text = block.text()
            if '\ufffc{width=' in text:
                for match in markdown_source.IMAGE_WIDTH.finditer(text):
                    if not match.start() or text[match.start() - 1] != '\ufffc':
                        continue
                    pos = block.position() + utf16_length(text[:match.start()])
                    c = QTextCursor(block)
                    c.setPosition(pos)
                    if c.charFormat().isImageFormat():
                        changes.append((pos, len(match[0]), min(16384, int(match[1]))))
            block = block.next()
        for pos, length, width in reversed(changes):
            c = QTextCursor(doc)
            c.setPosition(pos)
            fmt = c.charFormat().toImageFormat()
            c.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
            c.removeSelectedText()
            c.setPosition(pos - 1, QTextCursor.MoveMode.KeepAnchor)
            fmt.setWidth(width)
            c.setCharFormat(fmt)

    def _inline_md_html_images(self, doc):
        """把 NoHTML 模式下按字面显示的 <img> 标签替换成真正的内嵌图片。

        MarkdownNoHTML 是防截断/防注入的刚需（见 _render_md_preview），但
        README 常用 <img width=...> 控制图片尺寸。这里不引入 HTML 引擎，
        只把 <img> 文本换成 QTextImageFormat 内嵌图——加载走 baseUrl 相对
        路径的只读通道，与 markdown ![]() 图片完全同一条路，width/height
        属性映射到图片格式。代码块/行内代码里的 <img> 是示例代码，不动。
        """
        def _overlaps_mono(blk, start, end):
            it = blk.begin()
            while not it.atEnd():
                frag = it.fragment()
                fs = frag.position() - blk.position()
                if (frag.charFormat().fontFixedPitch()
                        and fs < end and start < fs + frag.length()):
                    return True
                it += 1
            return False

        replacements = []
        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            is_code = (bf.hasProperty(QTextFormat.Property.BlockCodeFence)
                       or bf.hasProperty(
                           QTextFormat.Property.BlockCodeLanguage)
                       or bf.nonBreakableLines())
            if not is_code:
                text = block.text()
                for m in IMAGE_TAG.finditer(text):
                    start = utf16_length(text[:m.start()])
                    end = start + utf16_length(m[0])
                    if _overlaps_mono(block, start, end):
                        continue
                    attrs = {k: v[3] for k, v in image_attributes(m[0]).items()}
                    src = attrs.get('src')
                    if not src:
                        continue
                    fmt = QTextImageFormat()
                    fmt.setName(src)
                    for attr, setter in (('width', fmt.setWidth),
                                         ('height', fmt.setHeight)):
                        val = (attrs.get(attr) or '').rstrip('px')
                        if val.isdigit():
                            setter(float(val))
                    replacements.append((block.position() + start, block.position() + end, fmt))
            block = block.next()

        # 从后往前替换，避免前面的替换使后面记录的位置失效
        for start, end, fmt in reversed(replacements):
            c = QTextCursor(doc)
            c.setPosition(start)
            c.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            c.removeSelectedText()
            c.insertImage(fmt)

    # <br> 换行标签；块首的容器开标签 / 块尾的闭标签；同块内成对的“<p>内容</p>”。
    # 注意 markdown 会把相邻行合并进同一段落：
    #   <div align="center">\n<img ...> → 一个 block「<div ...> ￼」
    #   **text**\n</div>              → 一个 block「text </div>」
    # 所以容器标签按“块首前缀/块尾后缀”识别，而不是按独占一行识别。
    _MD_BR_RE = re.compile(r'<br\s*/?>', re.IGNORECASE)
    _MD_TAG_OPEN_RE = re.compile(
        r'^\s*<(div|p|center|section)\b([^<>]*)>\s*', re.IGNORECASE)
    _MD_TAG_CLOSE_RE = re.compile(
        r'\s*</(div|p|center|section)\s*>\s*$', re.IGNORECASE)
    _MD_TAG_WRAP_RE = re.compile(
        r'^\s*(<(div|p|center|section)\b[^<>]*>)\s*(\S.*?)\s*(</\2\s*>)\s*$',
        re.IGNORECASE)
    _MD_ALIGN_ATTR_RE = re.compile(
        r'''align\s*=\s*["']?(center|left|right|justify)''', re.IGNORECASE)
    # HTML 注释（README 模板里常见）。跨空行的注释开闭会落在不同 block，
    # 配不上就保持字面——与容器标签同策略
    _MD_COMMENT_RE = re.compile(r'<!--.*?-->', re.DOTALL)

    def _apply_md_html_layout(self, doc):
        """把字面显示的 <br> 与对齐容器标签还原成对应排版（NoHTML 白名单第二批）。

        - <br> → 行分隔符 U+2028（同段内换行）
        - <div/p/center/section ...> ... </...> 容器：剥掉标签文本，按 align
          属性（<center> 视为居中）给 开块..闭块 范围内的 block 设对齐；
          没有 align 的容器只剥标签。剥完为空的 block 整行删除。
          开闭配不上对的标签保持字面显示不动。
        同样只做文本→格式的等价替换；代码块/行内代码里的标签是示例，不动。
        """
        aligns = {'center': Qt.AlignmentFlag.AlignHCenter,
                  'left': Qt.AlignmentFlag.AlignLeft,
                  'right': Qt.AlignmentFlag.AlignRight,
                  'justify': Qt.AlignmentFlag.AlignJustify}

        def _overlaps_mono(blk, start, end):
            it = blk.begin()
            while not it.atEnd():
                frag = it.fragment()
                fs = frag.position() - blk.position()
                if (frag.charFormat().fontFixedPitch()
                        and fs < end and start < fs + frag.length()):
                    return True
                it += 1
            return False

        def _container_align(open_tag_text, tag_name):
            am = self._MD_ALIGN_ATTR_RE.search(open_tag_text)
            if am:
                return aligns.get(am.group(1).lower())
            return aligns['center'] if tag_name.lower() == 'center' else None

        # 第一遍只收集，不动文档：blocks 快照、文本删改、对齐 op、容器开闭配对。
        # 开标签的剥除挂在 opens 栈上，配对成功才生效——不配对保持字面。
        blocks = []       # (pos, length, is_code, in_table)
        edits = []        # (start, end, replacement)
        align_ops = []    # (block_pos, AlignmentFlag)
        opens = []        # 栈: (tag, align_or_None, block_idx, strip_edit)
        pairs = []        # (open_idx, close_idx, align, [strip_edits])
        comment_blocks = []   # 剥掉注释后整块为空 → 整行删
        last_pos = 0

        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            is_code = (bf.hasProperty(QTextFormat.Property.BlockCodeFence)
                       or bf.hasProperty(
                           QTextFormat.Property.BlockCodeLanguage)
                       or bf.nonBreakableLines())
            in_table = QTextCursor(block).currentTable() is not None
            idx = len(blocks)
            blocks.append((block.position(), block.length(),
                           is_code, in_table))
            last_pos = block.position() + block.length()
            if is_code:
                block = block.next()
                continue
            text = block.text()
            p = block.position()

            # HTML 注释剥离。后续容器/br 匹配全部基于 masked（注释区替换成
            # 等长空格）：注释内的标签/<br> 是被注释掉的内容，不该生效，
            # 且等长屏蔽保证 masked 上的匹配位置与原文一一对应
            comment_spans = [
                (m.start(), m.end())
                for m in self._MD_COMMENT_RE.finditer(text)
                if not _overlaps_mono(block, m.start(), m.end())
            ]
            masked = text
            for cs, ce in comment_spans:
                masked = masked[:cs] + ' ' * (ce - cs) + masked[ce:]
            if comment_spans:
                if not masked.strip():
                    # 整块只有注释 → 整行删，不留空段落
                    comment_blocks.append(idx)
                    block = block.next()
                    continue
                for cs, ce in comment_spans:
                    edits.append((p + cs, p + ce, ''))

            # 同块既有注释又有容器标签的组合极罕见；两者的删除区间可能
            # 交叠（先删注释会使外层区间失效）→ 该块只剥注释、容器保持字面
            if comment_spans:
                wm = om = cm = None
            else:
                wm = self._MD_TAG_WRAP_RE.match(masked)
                om = self._MD_TAG_OPEN_RE.match(masked)
                cm = self._MD_TAG_CLOSE_RE.search(masked)
            if wm and not _overlaps_mono(block, 0, len(text)):
                # 同块成对：剥首尾标签（连同内侧空白），本块按 align 对齐
                flag = _container_align(wm.group(1), wm.group(2))
                if flag is not None:
                    align_ops.append((p, flag))
                edits.append((p + wm.start(1), p + wm.start(3), ''))
                edits.append((p + wm.end(3), p + wm.end(4), ''))
            elif om and not _overlaps_mono(block, om.start(), om.end()):
                flag = _container_align(om.group(0), om.group(1))
                if text[om.end():].strip():
                    strip = ('range', idx, p + om.start(), p + om.end())
                else:
                    strip = ('block', idx)   # 剥完为空 → 整行删
                opens.append((om.group(1).lower(), flag, idx, strip))
            elif cm and not _overlaps_mono(block, cm.start(), cm.end()):
                tag = cm.group(1).lower()
                # 就近配对同名开标签；配不上则保持字面
                for k in range(len(opens) - 1, -1, -1):
                    if opens[k][0] == tag:
                        if text[:cm.start()].strip():
                            strip = ('range', idx, p + cm.start(),
                                     p + cm.end())
                        else:
                            strip = ('block', idx)
                        pairs.append((opens[k][2], idx, opens[k][1],
                                      [opens[k][3], strip]))
                        del opens[k:]   # 更晚的未闭合标签一并放弃
                        break
            for m in self._MD_BR_RE.finditer(masked):
                if not _overlaps_mono(block, m.start(), m.end()):
                    edits.append((p + m.start(), p + m.end(),
                                  '\u2028'))  # 行分隔符：段内换行
            block = block.next()

        doc_end = last_pos - 1   # 最后一个 block 的 length 含文档终结符
        deleted = set()

        def _delete_block(bidx):
            """整行删（含分隔符；末 block 改吃前导分隔符）"""
            if bidx in deleted:
                return
            deleted.add(bidx)
            pos, length, _, _ = blocks[bidx]
            if pos + length > doc_end:
                edits.append((max(0, pos - 1), doc_end, ''))
            else:
                edits.append((pos, pos + length, ''))

        for bidx in comment_blocks:
            _delete_block(bidx)
        for open_idx, close_idx, flag, strips in pairs:
            for strip in strips:
                if strip[0] == 'block':
                    _delete_block(strip[1])
                else:
                    edits.append((strip[2], strip[3], ''))
            if flag is not None:
                # 开/闭标签与内容可能共享 block，范围取两端闭区间
                for bidx in range(open_idx, close_idx + 1):
                    pos, _, is_code, in_table = blocks[bidx]
                    if not is_code and not in_table and bidx not in deleted:
                        align_ops.append((pos, flag))

        # 先设对齐（不移动文本），再从后往前做文本删改
        for pos, flag in align_ops:
            abf = QTextBlockFormat()
            abf.setAlignment(flag)
            c = QTextCursor(doc)
            c.setPosition(pos)
            c.mergeBlockFormat(abf)
        for start, end, repl in sorted(edits, reverse=True):
            c = QTextCursor(doc)
            c.setPosition(start)
            c.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            c.removeSelectedText()
            if repl:
                c.insertText(repl)

    # 代码块 padding 块的标记属性（UserProperty 起始位，值 'top'/'bottom'）
    _MD_PAD_PROP = PAD

    def _prepare_md_blocks(self, doc, text):
        """排版结构准备（在精修之前做的文档手术，仅预览文档）。

        1. 代码块面板内边距：Qt 的块背景不含 padding，在每个代码围栏
           前后插入一个固定高度的空块（带同款底色）充当上下内边距，
           视觉上等价 GitHub 的代码面板。空块用 UserProperty 标记，
           精修 pass 据此设置高度/边距。
        2. 引用块左侧竖条：Qt 块格式没有单边 border，在每个引用块行首
           插入 U+258E（▎）字符染成边框色——GitHub 引用条的近似。
        文本插入只发生在预览文档，不触碰编辑器缓冲区。
        """
        def _is_code(blk):
            if not blk.isValid():
                return False
            f = blk.blockFormat()
            return (f.hasProperty(QTextFormat.Property.BlockCodeFence)
                    or f.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                    or f.nonBreakableLines())

        def _lang(blk):
            return blk.blockFormat().stringProperty(
                QTextFormat.Property.BlockCodeLanguage)

        # 收集：代码围栏（连续同语言 code 块）与引用块，全部先收集后修改
        runs = []      # (first_pos, last_block_end_pos, indent)
        quotes = []    # block_pos
        code_line_starts = []   # 每个代码行行首位置（插入左内边距空格用）
        sections = iter(fenced_sections(text.split("\n")))
        openers = {}
        section = next(sections, None)
        block = doc.begin()
        while block.isValid():
            if not _is_code(block):
                if block.blockFormat().hasProperty(QTextFormat.Property.BlockQuoteLevel):
                    quotes.append(block.position())
                block = block.next()
                continue

            first = block
            # Qt may merge neighbouring fences with the same language. Verify
            # each line before using a source boundary, including repeated lines.
            matched = 0
            # Qt omits a fence containing only empty lines.
            while section and not any(section[2]) and block.text():
                section = next(sections, None)
            body = section[2] if section else ()
            # Qt may discard leading empty lines in a fence.
            while matched < len(body) and not body[matched] and block.text():
                matched += 1
            while True:
                code_line_starts.append(block.position())
                if matched < len(body) and body[matched].strip() == block.text().strip():
                    matched += 1
                    if matched == len(body):
                        openers[first.position()] = section[0]
                        section = next(sections, None)
                        break
                else:
                    matched = len(body)
                nxt = block.next()
                if not _is_code(nxt) or _lang(nxt) != _lang(first):
                    break
                block = nxt
            runs.append((first.position(), block.position() + block.length() - 1,
                         first.blockFormat().indent()))
            block = block.next()

        # 从后往前做插入，避免位置失效
        edits = []   # (pos, kind, indent)
        for first_pos, last_end, indent in runs:
            edits.append((last_end, 'pad-bottom', indent))
            if first_pos > 0:
                edits.append((first_pos - 1, 'pad-top', indent))
            else:
                edits.append((0, 'first-header', indent))
        for qpos in quotes:
            edits.append((qpos, 'quote-bar', 0))
        for cpos in code_line_starts:
            if cpos:  # position zero moves when inserting the first header
                edits.append((cpos, 'code-left-pad', 0))
        edits.sort(reverse=True)

        bar_fmt = QTextCharFormat()
        bar_fmt.setForeground(QColor(self.theme.get('border', '#3d3d5c')))
        # pad 块用小字号控制高度（空块行高跟随块字符格式的字体）。
        # 不能用 LineHeight FixedHeight：布局占整行高、绘制只画固定高度，
        # 面板区域会整体错位出现「代码行被裁半」的假象（实测踩过）
        pad_char = QTextCharFormat()
        pad_char.setFontPointSize(max(4.0, (self._editor_point_size + 1) * 0.42))
        for pos, kind, indent in edits:
            c = QTextCursor(doc)
            c.setPosition(pos)
            if kind == 'quote-bar':
                c.insertText('▎ ', bar_fmt)
            elif kind == 'code-left-pad':
                # 面板左内边距：textIndent 会把含 CJK 行的块背景一并右移
                # 造成左缘缺口，改插两个真实空格（仅预览文档；从预览复制
                # 会带统一的两格前导空格，相对缩进不受影响）
                c.insertText('  ')
            else:
                nbf = QTextBlockFormat()
                nbf.setProperty(self._MD_PAD_PROP,
                                'top' if kind == 'pad-top' else 'bottom')
                nbf.setIndent(indent)   # 与围栏同缩进，面板左缘对齐
                if kind in ('pad-top', 'first-header'):
                    start = 0 if kind == 'first-header' else pos + 1
                    if start in openers:
                        nbf.setProperty(FENCE_LINE, openers[start])
                if kind == 'first-header':
                    original = c.blockFormat()
                    nbf.setProperty(self._MD_PAD_PROP, 'top')
                    c.setBlockFormat(nbf)
                    c.setBlockCharFormat(pad_char)
                    c.insertBlock(original)
                    c.insertText('  ')
                else:
                    c.insertBlock(nbf, pad_char)

    # 标题排版表：级别 → (字号倍率, 上留白, 下留白)，留白以正文字号为单位。
    # 仿 GitHub 阅读视图的比例：H1 约 1.7 倍正文而非 Qt 默认的 2 倍。
    _MD_HEADING_STYLE = {
        1: (1.70, 1.5, 0.65),
        2: (1.40, 1.3, 0.55),
        3: (1.20, 1.1, 0.45),
        4: (1.05, 1.0, 0.40),
        5: (0.95, 1.0, 0.40),
        6: (0.85, 1.0, 0.40),
    }

    def _size_table(self, table, widths):
        """Keep short words intact and use less padding in narrow previews."""
        width = max(100, self._md_browser.viewport().width() - 10)
        base = self._editor_point_size + 1
        compact = width < sum(widths) + len(widths) * (base + 2)
        padding = max(1, int(base * .16)) if compact else base * .5
        scale = max(.85, min(1, (width - (2 * padding + 2) * len(widths))
                               / max(1, sum(widths))))
        tf = table.format()
        previous = tf.doubleProperty(QTextFormat.Property.UserProperty + 12) or 1.0
        if table.rows() * table.columns() > 4000:
            # Avoid formatting every cell again on each resize of a large grid.
            scale = 1.0
        if scale != previous:
            char = QTextCharFormat()
            char.setFontPointSize(base * scale)
            cursor = table.firstCursorPosition()
            cursor.beginEditBlock()
            try:
                for row in range(table.rows()):
                    for col in range(table.columns()):
                        cell = table.cellAt(row, col)
                        selection = cell.firstCursorPosition()
                        selection.setPosition(cell.lastCursorPosition().position(),
                                              QTextCursor.MoveMode.KeepAnchor)
                        selection.mergeCharFormat(char)
            finally:
                cursor.endEditBlock()
        tf.setProperty(QTextFormat.Property.UserProperty + 12, scale)
        # Keep compact tables fitted, but stop shrinking very wide tables.
        minimum = sum(max(base * 4, n * .85) for n in widths) + (2 * padding + 2) * len(widths)
        if minimum > width and len(widths) >= 7:
            if len(widths) >= 20:
                minimum = max(minimum, base * 6 * len(widths))
            tf.setWidth(QTextLength(QTextLength.Type.FixedLength, minimum))
        elif compact:
            # Variable width can round the last column beyond the viewport.
            tf.setWidth(QTextLength(QTextLength.Type.FixedLength, width - 4))
        else:
            tf.setWidth(QTextLength(QTextLength.Type.VariableLength, 0))
        tf.setCellPadding(padding)
        if tf != table.format():
            table.setFormat(tf)

    def _mixed_spacing(self, doc):
        if doc.characterCount() >= 100_000:
            return None
        spacing = QTextCharFormat()
        spacing.setFontLetterSpacingType(QFont.SpacingType.AbsoluteSpacing)
        spacing.setFontLetterSpacing((self._editor_point_size + 1) * .16)
        return spacing

    def _polish_md_document(self, doc, export_theme=None, export_size=None):
        """setMarkdown 之后的排版精修（只改预览文档的显示格式，不碰编辑器缓冲区）。

        Qt 原生 markdown 排版直接看很粗糙：H1 是正文 2 倍大且上下零留白、
        全文无行距、代码块无底色、引用块左右各硬缩进 40px、表格是零内边距
        的默认灰线。这里逐 block 重排：标题按倍率表收敛并加留白、正文/列表
        加行距与段距、代码块加底色和等宽字号、行内代码加底色小片、引用块
        改浅色窄缩进、表格加内边距。字号全部相对正文字号计算，缩放时
        set_editor_point_size 会重渲染，各级字号随之重算。
        """
        theme = export_theme or self._reader_theme()
        base = float(export_size or self._editor_point_size + 1)   # 与 QSS 里预览正文字号一致
        heading_fg = QColor(theme.get('text', '#eaeaea'))
        dim_fg = QColor(theme.get('text_dim', '#888888'))
        editor_bg = QColor(theme.get('terminal_bg', '#282c34'))
        code_bg = code_background(theme)
        subtle_bg = QColor(*(round((a + b) / 2) for a, b in
                            zip(editor_bg.getRgb()[:3], code_bg.getRgb()[:3])))
        dim_fg = readable_color(dim_fg, subtle_bg, 5.5)
        accent = theme.get('accent', '#667eea')
        link_fg = readable_color(accent, editor_bg, 5.0)
        quote_link = readable_color(accent, subtle_bg, 5.0)
        inline_fg = readable_color(heading_fg, code_bg, 6.0)
        spacing = self._mixed_spacing(doc)
        mono_families = self.code_font().families() or default_editor_font().families()
        prop_h = QTextBlockFormat.LineHeightTypes.ProportionalHeight.value

        def _is_code_block(blk):
            if not blk.isValid():
                return False
            f = blk.blockFormat()
            return (f.hasProperty(QTextFormat.Property.BlockCodeFence)
                    or f.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                    or f.nonBreakableLines())

        edit_cursor = QTextCursor(doc)
        edit_cursor.beginEditBlock()
        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            lvl = bf.headingLevel()
            sel = QTextCursor(block)
            sel.movePosition(QTextCursor.MoveOperation.EndOfBlock,
                             QTextCursor.MoveMode.KeepAnchor)
            nbf = QTextBlockFormat()

            if lvl:
                scale, top, bottom = self._MD_HEADING_STYLE.get(
                    lvl, (1.0, 1.0, 0.4))
                # FontSizeAdjustment（h1 高达 2 倍）只要存在就会盖过显式字号，
                # 而 mergeCharFormat 删不掉属性 → 逐 fragment 复制原格式、
                # clearProperty 后整体替换（保留链接/行内代码等其余属性）。
                # 先收集再应用：改格式会分裂/合并 fragment，边遍历边改会使
                # 迭代器失效
                frags = []
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    frags.append((frag.position(), frag.length(),
                                  QTextCharFormat(frag.charFormat())))
                    it += 1
                for fpos, flen, hcf in frags:
                    hcf.clearProperty(
                        QTextFormat.Property.FontSizeAdjustment)
                    hcf.setFontPointSize(base * scale)
                    hcf.setFontWeight(QFont.Weight.Bold if lvl <= 2
                                      else QFont.Weight.DemiBold)
                    hcf.setForeground(link_fg if hcf.isAnchor() else heading_fg)
                    fsel = QTextCursor(doc)
                    fsel.setPosition(fpos)
                    fsel.setPosition(fpos + flen,
                                     QTextCursor.MoveMode.KeepAnchor)
                    fsel.setCharFormat(hcf)
                nbf.setTopMargin(base * top)
                nbf.setBottomMargin(base * bottom)
                nbf.setLineHeight(125, prop_h)
            elif block.blockFormat().hasProperty(self._MD_PAD_PROP):
                # 代码面板的上/下内边距块（_prepare_md_blocks 插入）：
                # 固定小高度 + 代码底色；外边距承接整个围栏的段间距
                kind = block.blockFormat().stringProperty(self._MD_PAD_PROP)
                nbf.setBackground(code_bg)
                if kind == 'top':
                    header_font = QTextCharFormat()
                    header_font.setFontPointSize(base * 1.25)
                    sel.setBlockCharFormat(header_font)
                nbf.setTopMargin(base * 0.7 if kind == 'top' else 0.0)
                nbf.setBottomMargin(base * 0.7 if kind == 'bottom' else 0.0)
            elif _is_code_block(block):
                # 代码块每行一个 block：整片底色相连，行首缩进当左内边距用。
                # 上下外边距由 _prepare_md_blocks 插入的 padding 块承接
                # （它们同时充当面板的上下内边距），本体全部归零。
                # 不能加比例行距——多出的行间空隙不带底色会切断底色片
                nbf.setBackground(code_bg)
                if export_theme is None and self._md_browser.code_numbers:
                    nbf.setLeftMargin(base * 3.6)
                # 不用 textIndent 做左内边距：含 CJK/破折号的行会把块背景
                # 一并右移 textIndent 宽度（纯 ASCII 行不移），面板左缘出现
                # 参差缺口。左内边距改由每行行首的真实空格观感承担（无）
                # ——保持背景完全平齐优先
                nbf.setNonBreakableLines(False)
                nbf.setTextIndent(0.0)
                nbf.setTopMargin(0.0)
                nbf.setBottomMargin(0.0)
                ccf = QTextCharFormat()
                ccf.setFontFamilies(mono_families)
                ccf.setFontPointSize(base * 0.9)
                sel.mergeCharFormat(ccf)
            elif bf.hasProperty(QTextFormat.Property.BlockQuoteLevel):
                # GitHub 式引用：行首 ▎竖条（_prepare_md_blocks 插入）+
                # 暗色文字 + 小缩进
                qlvl = max(1, bf.intProperty(QTextFormat.Property.BlockQuoteLevel))
                nbf.setLeftMargin(base * 0.4 * qlvl)
                nbf.setRightMargin(0.0)
                nbf.setTopMargin(base * 0.4)
                nbf.setBottomMargin(base * 0.4)
                nbf.setLineHeight(150, prop_h)
                nbf.setBackground(subtle_bg)
                qcf = QTextCharFormat()
                qcf.setForeground(dim_fg)
                sel.mergeCharFormat(qcf)
                if block.text().startswith('▎'):
                    bar = QTextCursor(block)
                    bar.movePosition(QTextCursor.MoveOperation.NextCharacter,
                                     QTextCursor.MoveMode.KeepAnchor)
                    qcf.setForeground(QColor(theme.get('accent', '#667eea')))
                    bar.mergeCharFormat(qcf)
            elif bf.hasProperty(
                    QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                nbf.setTopMargin(base * 0.9)
                nbf.setBottomMargin(base * 0.9)
            elif QTextCursor(block).currentTable() is not None:
                if not block.text():
                    # Qt 导入怪癖：表格前若紧跟引用块等结构，帧分隔的空 block
                    # 会留在第一个单元格里，把表头文字顶下去一行 → 压成 1px
                    nbf.setLineHeight(
                        1.0,
                        QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                    nbf.setTopMargin(0.0)
                    nbf.setBottomMargin(0.0)
                else:
                    # 单元格正文：行距略收紧，别带上段落的大段距
                    nbf.setLineHeight(135, prop_h)
                    nbf.setTopMargin(2.0)
                    nbf.setBottomMargin(2.0)
            elif block.textList() is not None:
                nbf.setLineHeight(150, prop_h)
                nbf.setTopMargin(base * 0.15)
                nbf.setBottomMargin(base * 0.15)
                nbf.setLeftMargin(base * 0.5)   # 列表整体右移，靠近 GitHub 缩进
            elif not block.text().strip():
                # 结构分隔用的空 block（引用/表格后 Qt 会插一个）：不占空间
                nbf.setTopMargin(0.0)
                nbf.setBottomMargin(0.0)
            else:
                style = self._reading_style if self._focus_dialog else {}
                nbf.setLineHeight(style.get('lines', 158), prop_h)
                nbf.setTopMargin(0.0)
                nbf.setBottomMargin(base * style.get('spacing', 60) / 100)
            # 含内嵌图片（U+FFFC）的行禁用比例行距：Qt 按“行内最高元素×比例”
            # 算行高，多出的百分比全是空白——大图下方会凭空出现整屏空隙
            if '\ufffc' in block.text():  # ObjectReplacementCharacter 即内嵌图
                nbf.clearProperty(QTextFormat.Property.LineHeight)
                # LineHeightType 必须一起清：只清高度会留下
                # “Proportional + 0%”，整行塌成零高、图片压到后续内容上
                nbf.clearProperty(QTextFormat.Property.LineHeightType)
            sel.mergeBlockFormat(nbf)

            # 行内元素精修（整块代码已在上面处理，标题的 fragment 已整体替换）：
            # 行内代码 → 等宽小片 + 底色 + 提亮；链接 → 主题 accent 色
            # （QSS 样式表下 palette 的 Link 色不生效，锚点会渲染成默认纯蓝）
            if not _is_code_block(block) and not lvl:
                patches = []   # 先收集再应用，理由同标题分支
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    fcf = frag.charFormat()
                    patch = None
                    if fcf.fontFixedPitch():
                        patch = QTextCharFormat()
                        patch.setBackground(code_bg)
                        patch.setForeground(inline_fg)
                        patch.setFontFamilies(mono_families)
                        patch.setFontPointSize(base * 0.96)
                    elif fcf.isAnchor():
                        patch = QTextCharFormat()
                        patch.setForeground(quote_link if bf.hasProperty(
                            QTextFormat.Property.BlockQuoteLevel) else link_fg)
                        patch.setFontUnderline(True)
                    elif not fcf.isImageFormat():
                        # Qt skips bare links next to CJK punctuation. Keep
                        # existing anchors and code spans exactly as parsed.
                        text = frag.text()
                        if '://' in text or 'www.' in text:
                            for left, right, target in plain_url_spans(text):
                                url = QUrl(target, QUrl.ParsingMode.StrictMode)
                                if not url.isValid() or not url.host():
                                    continue
                                fmt = QTextCharFormat()
                                fmt.setAnchor(True)
                                fmt.setAnchorHref(target)
                                fmt.setForeground(quote_link if bf.hasProperty(
                                    QTextFormat.Property.BlockQuoteLevel) else link_fg)
                                fmt.setFontUnderline(True)
                                patches.append((frag.position() + utf16_length(text[:left]),
                                                utf16_length(text[left:right]), fmt))
                    if spacing is not None and not fcf.fontFixedPitch():
                        for offset in mixed_offsets(frag.text(), frag.position()):
                            patches.append((offset, 1, spacing))
                    if patch is not None:
                        patches.append(
                            (frag.position(), frag.length(), patch))
                    it += 1
                for fpos, flen, patch in patches:
                    fsel = QTextCursor(doc)
                    fsel.setPosition(fpos)
                    fsel.setPosition(fpos + flen,
                                     QTextCursor.MoveMode.KeepAnchor)
                    fsel.mergeCharFormat(patch)
            block = block.next()

        # 表格：默认零内边距 + 2px 缝隙灰线 → 实线边框 + 内边距 + 上下留白
        border_col = QColor(theme.get('border', '#3d3d5c'))

        def _fix_tables(frame):
            for child in frame.childFrames():
                _fix_tables(child)
                if isinstance(child, QTextTable):
                    tf = child.format()
                    widths = [0] * child.columns()
                    # Sample a bounded number of rows so large tables stay responsive.
                    for r in range(min(32, child.rows())):
                        for col in range(child.columns()):
                            cell = child.cellAt(r, col)
                            start = cell.firstCursorPosition()
                            words = re.findall(r'[A-Za-z0-9_-]+', start.block().text())
                            if words:
                                metrics = QFontMetrics(start.charFormat().font())
                                longest = max(metrics.horizontalAdvance(word[:18]) for word in words)
                                widths[col] = max(widths[col], min(base * 10, longest + 3))
                    # Resolving collapsed borders makes Qt repaint an entire large grid
                    # on every horizontal scroll, including cells outside the viewport.
                    large_grid = child.rows() * child.columns() > 4000
                    if large_grid:
                        tf.setBorderCollapse(False)
                    tf.setCellSpacing(0.0)
                    tf.setBorder(1.0)
                    tf.setBorderBrush(border_col)
                    tf.setBorderStyle(
                        QTextFrameFormat.BorderStyle.BorderStyle_Solid)
                    tf.setTopMargin(base * 0.6)
                    tf.setBottomMargin(base * 0.6)
                    child.setFormat(tf)
                    if export_theme is None:
                        self._md_tables.append((child, widths))
                        self._size_table(child, widths)
                    else:
                        tf.setCellPadding(4)
                        child.setFormat(tf)
                    for row in range(0, 1 if large_grid else child.rows(), 2):
                        for col in range(child.columns()):
                            cell = child.cellAt(row, col)
                            cf = cell.format()
                            cf.setBackground(code_bg if row == 0 else subtle_bg)
                            cell.setFormat(cf)

        _fix_tables(doc.rootFrame())
        edit_cursor.endEditBlock()
