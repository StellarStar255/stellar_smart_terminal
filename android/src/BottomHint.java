package dev.stellar.smartterminal.phone;

import android.text.*;
import android.text.style.ClickableSpan;
import android.view.*;
import android.widget.TextView;
import java.util.regex.*;

/** The Codex footer is part of the remote screen, independent of local scrolling. */
final class BottomHint implements View.OnTouchListener {
  private static final Pattern BADGE =
      Pattern.compile(
          "(?im)^[ \\t]*(?:New activity[ \\t]+·[ \\t]+)?"
              + "(↓[ \\t]+Back to bottom[ \\t]+[·-][ \\t]+esc)[ \\t]*$");

  static void mark(Spannable text, String program, Runnable action) {
    if (!"codex".equals(program) || text.length() == 0) return;
    // Only the last complete badge near the prompt. Never link a mention in prose.
    int from = text.length();
    for (int n = 0; n < 12 && from > 0; n++) from = TextUtils.lastIndexOf(text, '\n', from - 1);
    Matcher match = BADGE.matcher(text).region(from + 1, text.length());
    int start = -1, end = -1;
    while (match.find()) {
      start = match.start(1);
      end = match.end(1);
    }
    if (start < 0) return;
    text.setSpan(
        new ClickableSpan() {
          @Override
          public void updateDrawState(TextPaint paint) {
            paint.setUnderlineText(true);
          }

          @Override
          public void onClick(View view) {
            CharSequence current = ((TextView) view).getText();
            if (current instanceof Spanned && ((Spanned) current).getSpanStart(this) >= 0)
              action.run();
          }
        },
        start,
        end,
        Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
  }

  private ClickableSpan pressed;
  private float x, y;

  private ClickableSpan hit(TextView view, MotionEvent e) {
    Layout layout = view.getLayout();
    if (layout == null || !(view.getText() instanceof Spanned)) return null;
    float px = e.getX() - view.getTotalPaddingLeft() + view.getScrollX();
    int py = (int) e.getY() - view.getTotalPaddingTop() + view.getScrollY();
    if (py < 0 || py >= layout.getHeight()) return null;
    int line = layout.getLineForVertical(py);
    if (px < layout.getLineLeft(line) || px >= layout.getLineRight(line)) return null;
    int offset = layout.getOffsetForHorizontal(line, px);
    ClickableSpan[] links =
        ((Spanned) view.getText()).getSpans(offset, offset, ClickableSpan.class);
    return links.length == 0 ? null : links[0];
  }

  @Override
  public boolean onTouch(View v, MotionEvent e) {
    TextView view = (TextView) v;
    int event = e.getActionMasked();
    if (event == MotionEvent.ACTION_DOWN) {
      x = e.getX();
      y = e.getY();
      pressed = hit(view, e);
      return pressed != null;
    }
    if (pressed == null) return false;
    if (event == MotionEvent.ACTION_CANCEL
        || e.getPointerCount() != 1
        || Math.hypot(e.getX() - x, e.getY() - y)
            > ViewConfiguration.get(v.getContext()).getScaledTouchSlop()
        || e.getEventTime() - e.getDownTime() >= ViewConfiguration.getLongPressTimeout()) {
      pressed = null;
    } else if (event == MotionEvent.ACTION_UP) {
      ClickableSpan link = pressed;
      pressed = null;
      if (link == hit(view, e)) link.onClick(view);
    }
    return true;
  }
}
