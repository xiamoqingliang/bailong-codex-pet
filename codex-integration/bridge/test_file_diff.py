"""Full added contents and all edit hunks in the before/after comparison."""
import os
import unittest
from file_diff import comparison_rows, create_file_views, file_placeholder, render_file_diff


class FileDiffTests(unittest.TestCase):
    def test_added_file_is_complete_verbatim_even_when_lines_look_like_a_patch(self):
        content = '\n'.join(['# 新文件', '-这是文件内容', '+也是文件内容', '@@ -1 +1 @@'] +
                            [f'代码第{i}行' for i in range(80)] + ['最后一行'])
        rows = comparison_rows(content, 'add')
        self.assertEqual([row['right'] for row in rows], content.splitlines())
        self.assertEqual(rows[-1]['new'], len(content.splitlines()))
        self.assertTrue(all(row['left'] == '' and row['change'] == 'add' for row in rows))

    def test_deleted_file_shows_all_original_content(self):
        content = '原文件第一行\n原文件第二行\n原文件最后一行'
        rows = comparison_rows(content, 'delete')
        self.assertEqual([row['left'] for row in rows], content.splitlines())
        self.assertTrue(all(row['right'] == '' and row['change'] == 'delete' for row in rows))

    def test_replacements_align_and_hunk_line_numbers_are_preserved(self):
        diff = '@@ -10,3 +10,3 @@\n 保留\n-旧值\n+新值\n 仍保留\n@@ -100,2 +100,1 @@\n-删除的行\n 末尾上下文'
        rows = comparison_rows(diff, 'update')
        changed = [row for row in rows if row['change'] == 'replace']
        self.assertEqual(changed, [{'left': '旧值', 'right': '新值', 'old': 11, 'new': 11, 'change': 'replace'}])
        deleted = next(row for row in rows if row['change'] == 'delete')
        self.assertEqual((deleted['old'], deleted['left']), (100, '删除的行'))
        self.assertEqual(rows[-1]['right'], '末尾上下文')

    def test_all_later_hunks_are_retained(self):
        diff = '\n'.join(f'@@ -{i * 20},1 +{i * 20},1 @@\n-旧值{i}\n+新值{i}' for i in range(1, 30))
        rows = comparison_rows(diff, 'update')
        self.assertEqual(sum(row['change'] == 'hunk' for row in rows), 29)
        self.assertEqual(rows[-1]['right'], '新值29')

    def test_file_headers_and_no_newline_marker_are_not_treated_as_code(self):
        rows = comparison_rows('--- old.py\n+++ new.py\n@@ -1 +1 @@\n-old\n+new\n\\ No newline at end of file', 'update')
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]['left'], 'old')
        self.assertEqual(rows[-1]['right'], 'new')

    def test_html_has_both_columns_highlights_and_escaped_code(self):
        rendered = render_file_diff({'kind': 'update', 'diff': '@@ -1 +1 @@\n-<script>old</script>\n+<b>new</b>'})
        self.assertIn('原文件', rendered)
        self.assertIn('新文件', rendered)
        self.assertIn('#fbe9ec', rendered)
        self.assertIn('#e7f4eb', rendered)
        self.assertIn('&lt;script&gt;old', rendered)
        self.assertNotIn('<script>', rendered)
        self.assertNotIn('pre-wrap', rendered)
        self.assertIn('white-space:pre', rendered)


class FilePanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from bridge_loader import load_original_module
        load_original_module()
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication(['file-diff-test'])

    def setUp(self):
        from PySide6.QtWidgets import QTextBrowser
        self.view = QTextBrowser()
        self.view.resize(840, 600)
        self.manager = create_file_views(self.view)
        self.view.setHtml(file_placeholder('test'))
        self.view.show()
        self.app.processEvents()

    def tearDown(self):
        from PySide6.QtCore import QCoreApplication, QEvent
        self.view.close()
        self.view.deleteLater()
        QCoreApplication.sendPostedEvents(self.view, QEvent.Type.DeferredDelete)

    def panel(self, diff, kind='update'):
        self.manager.sync({'test': {'kind': kind, 'diff': diff}})
        self.app.processEvents()
        self.app.processEvents()
        return self.manager.panels['test']

    def test_comparison_preserves_single_code_font_for_mixed_text(self):
        panel = self.panel('@@ -1 +1 @@\n-name = "原文"\n+name = "新版"')
        for editor in panel.editors:
            self.assertEqual(editor.font().families(), ['Consolas'])
            self.assertEqual(editor.font().pixelSize(), 12)

    def test_chinese_after_emoji_keeps_its_position_and_change_colours(self):
        from bailong_theme import DEFAULT_FONT_FAMILY
        from file_diff import code_html
        text = '🐉x中文<b>原文</b>'
        panel = self.panel(text, 'add')
        self.assertEqual(panel.after.toPlainText(), text)
        formats = panel.after.document().begin().layout().formats()
        runs = [(fmt.start, fmt.length) for fmt in formats
                if fmt.format.fontFamilies() == [DEFAULT_FONT_FAMILY]]
        self.assertEqual(runs, [(3, 2), (8, 2)])
        self.assertTrue(all(fmt.format.background().color().name() == '#e7f4eb' for fmt in formats))
        self.view.setHtml('<pre>' + code_html(text) + '</pre>')
        self.assertEqual(self.view.toPlainText(), text)

    def test_one_horizontal_bar_keeps_last_rows_aligned_in_both_directions(self):
        from PySide6.QtGui import QTextCursor
        for long_side in (0, 1):
            prefixes = ['a', 'b']
            prefixes[long_side] *= 120
            diff = '@@ -1,80 +1,80 @@\n' + '\n'.join(
                sign + prefix + str(i) for sign, prefix in zip('-+', prefixes) for i in range(80))
            panel = self.panel(diff)
            for width in (680, 1000):
                self.view.resize(width, 600)
                self.app.processEvents()
                self.app.processEvents()
                self.assertTrue(panel.editors[long_side].horizontalScrollBar().isVisible())
                self.assertFalse(panel.editors[1 - long_side].horizontalScrollBar().isVisible())
                self.assertEqual(panel.before.viewport().height(), panel.after.viewport().height())
                for editor in panel.editors:
                    bar = editor.verticalScrollBar()
                    self.assertGreater(bar.maximum(), 0)
                    bar.setValue(bar.maximum())
                    self.assertEqual(panel.before.firstVisibleBlock().blockNumber(),
                                     panel.after.firstVisibleBlock().blockNumber())
                    last = [e.cursorRect(QTextCursor(e.document().lastBlock())).top() for e in panel.editors]
                    self.assertEqual(last[0], last[1])
                    bar.setValue(0)

    def test_swapping_the_long_side_at_the_bottom_preserves_both_positions(self):
        header = '@@ -1,80 +1,80 @@\n'
        long_line = 'x' * 120 + '\n'
        panel = self.panel(header + ('-' + long_line) * 80 + '+b\n' * 80)
        bar = panel.before.verticalScrollBar()
        bar.setValue(bar.maximum())
        self.panel(header + '-a\n' * 80 + ('+' + long_line) * 80)
        for editor in panel.editors:
            self.assertEqual(editor.verticalScrollBar().value(), bar.maximum())

    def test_horizontal_scrolling_stays_linked_and_short_revisions_hide_both_bars(self):
        panel = self.panel('@@ -1 +1 @@\n-' + 'old ' * 100 + '\n+' + 'new ' * 100)
        panel.before.horizontalScrollBar().setValue(100)
        self.assertEqual(panel.after.horizontalScrollBar().value(), 100)
        panel.after.horizontalScrollBar().setValue(50)
        self.assertEqual(panel.before.horizontalScrollBar().value(), 50)
        self.panel('@@ -1 +1 @@\n-old\n+new')
        for editor in panel.editors:
            self.assertFalse(editor.horizontalScrollBar().isVisible())
            self.assertEqual(editor.viewportMargins().bottom(), 0)

    def test_empty_changes_are_highlighted_only_on_the_changed_side_without_adding_text(self):
        from PySide6.QtGui import QTextFormat
        for header, sign, side, color in (('@@ -1,2 +1,3 @@', '+', 1, '#e7f4eb'),
                                          ('@@ -1,3 +1,2 @@', '-', 0, '#fbe9ec')):
            panel = self.panel(header + '\n first\n' + sign + '\n last')
            for editor in panel.editors:
                self.assertEqual(editor.toPlainText(), header + '\nfirst\n\nlast')
            self.assertFalse(panel.editors[1 - side].extraSelections())
            selection, = panel.editors[side].extraSelections()
            self.assertEqual(selection.cursor.blockNumber(), 2)
            self.assertEqual(selection.format.background().color().name(), color)
            self.assertTrue(selection.format.boolProperty(QTextFormat.Property.FullWidthSelection))
        self.panel('@@ -1,3 +1,3 @@\n first\n \n-last\n+end')
        self.assertFalse(any(e.extraSelections() for e in panel.editors))

    def test_empty_lines_in_whole_files_exclude_the_trailing_paragraph(self):
        for kind, side in (('add', 1), ('delete', 0)):
            panel = self.panel('first\r\n\r\nlast\r\n', kind)
            self.assertEqual(panel.editors[side].toPlainText(), 'first\n\nlast\n')
            self.assertEqual([s.cursor.blockNumber() for s in panel.editors[side].extraSelections()], [1])
            self.assertFalse(panel.editors[1 - side].extraSelections())
