package dev.stellar.smartterminal.phone;

import android.graphics.drawable.Drawable;
import android.view.*;
import android.widget.*;
import java.util.*;
import java.util.function.Consumer;

// The first child of rows is the heading. Keep the actual child order intact
// during a drag so cancellation never needs to reconstruct the list.
final class PaneList extends ScrollView {
  private final LinearLayout rows;
  private final Consumer<List<String>> dropped;
  private final float density;
  private View moving;
  private Drawable background;
  private float y, grab;
  private int from, to;
  private boolean tracking;
  private Runnable deferred;

  PaneList(LinearLayout rows, Consumer<List<String>> dropped) {
    super(rows.getContext());
    this.rows = rows;
    this.dropped = dropped;
    density = getResources().getDisplayMetrics().density;
    addView(rows);
  }

  boolean defer(Runnable update) {
    if (!tracking) return false;
    deferred = update;
    return true;
  }

  void addPane(View row, String session) {
    row.setTag(session);
    row.setOnLongClickListener(
        v -> {
          if (!tracking || rows.getChildCount() < 3 || moving != null) return false;
          moving = v;
          from = to = rows.indexOfChild(v);
          grab = y + getScrollY() - v.getTop();
          background = v.getBackground();
          v.setBackgroundColor(0xff474035);
          v.setTranslationZ(8 * density);
          requestDisallowInterceptTouchEvent(true);
          return true;
        });
    rows.addView(row);
  }

  @Override
  public boolean dispatchTouchEvent(MotionEvent e) {
    int action = e.getActionMasked();
    if (action == MotionEvent.ACTION_DOWN) tracking = true;
    y = e.getY();
    if (moving != null) {
      if (action == MotionEvent.ACTION_MOVE) {
        position();
        removeCallbacks(edge);
        postOnAnimation(edge);
        return true;
      }
      if (action == MotionEvent.ACTION_UP) position();
      // Cancel the original button gesture, even when the row did not move.
      MotionEvent cancel = MotionEvent.obtain(e);
      cancel.setAction(MotionEvent.ACTION_CANCEL);
      super.dispatchTouchEvent(cancel);
      cancel.recycle();
      finish(action == MotionEvent.ACTION_UP && e.getX() >= 0 && e.getX() < getWidth());
      return true;
    }
    boolean handled = super.dispatchTouchEvent(e);
    if (action == MotionEvent.ACTION_CANCEL || action == MotionEvent.ACTION_UP || !handled)
      finish(false);
    return handled;
  }

  private final Runnable edge =
      new Runnable() {
        public void run() {
          if (moving == null) return;
          float margin = Math.min(56 * density, getHeight() / 4f);
          float distance = y < margin ? y - margin : Math.max(0, y - getHeight() + margin);
          int speed = Math.round(Math.max(-10 * density, Math.min(10 * density, distance / 5)));
          if (speed != 0 && canScrollVertically(speed)) {
            scrollBy(0, speed);
            position();
            postOnAnimation(this);
          }
        }
      };

  private void position() {
    int height = moving.getHeight();
    float top =
        Math.max(
            rows.getChildAt(1).getTop(),
            Math.min(y + getScrollY() - grab, rows.getHeight() - rows.getPaddingBottom() - height));
    moving.setTranslationY(top - moving.getTop());
    to = from;
    for (int i = 1; i < rows.getChildCount(); i++) {
      View row = rows.getChildAt(i);
      if (row == moving) continue;
      float middle = row.getTop() + row.getHeight() / 2f;
      boolean shift = i < from ? top < middle : top + height > middle;
      if (shift) to = i < from ? Math.min(to, i) : Math.max(to, i);
      row.setTranslationY(shift ? (i < from ? height : -height) : 0);
    }
  }

  void finish(boolean commit) {
    tracking = false;
    removeCallbacks(edge);
    Runnable update = deferred;
    deferred = null;
    if (moving != null) {
      moving.setBackground(background);
      moving.setTranslationZ(0);
      moving = null;
      background = null;
      requestDisallowInterceptTouchEvent(false);
      List<String> order = new ArrayList<>();
      for (int i = 1; i < rows.getChildCount(); i++) {
        View row = rows.getChildAt(i);
        row.setTranslationY(0);
        order.add((String) row.getTag());
      }
      if (commit && from != to) {
        order.add(to - 1, order.remove(from - 1));
        dropped.accept(order);
        return;
      }
    }
    if (update != null) update.run();
  }

  @Override
  protected void onDetachedFromWindow() {
    deferred = null;
    finish(false);
    super.onDetachedFromWindow();
  }
}
