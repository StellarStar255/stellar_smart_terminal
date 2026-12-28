package dev.stellar.smartterminal.phone;

import android.content.Context;
import android.view.MotionEvent;
import android.widget.ScrollView;
import java.util.UUID;
import java.util.function.Predicate;
import org.json.JSONObject;

/** Keep native scrolling and flings local. Only finger travel beyond an edge controls the TUI. */
final class TerminalScroll extends ScrollView {
  private final Predicate<JSONObject> send;
  private final Runnable failed;
  private final float density;
  private String target = "", session = "", alternate = "";
  private String ticket;
  private float x, y, travel;
  private boolean tracking, follow, stopFling;
  private int direction, deferred;
  private final Runnable timeout = () -> complete(false);

  TerminalScroll(Context context, Predicate<JSONObject> send, Runnable failed) {
    super(context);
    this.send = send;
    this.failed = failed;
    density = getResources().getDisplayMetrics().density;
    setOverScrollMode(OVER_SCROLL_NEVER);
  }

  // A posted scroll may run before measurement or after the first draw.
  // Resolve the new range as part of the same layout as the new text.
  void followNextLayout(boolean paneChanged) {
    stopFling |= paneChanged;
    follow = true;
    requestLayout();
  }

  @Override
  protected void onLayout(boolean changed, int left, int top, int right, int bottom) {
    super.onLayout(changed, left, top, right, bottom);
    if (follow) {
      follow = false;
      if (getChildCount() > 0) scrollTo(0, getChildAt(0).getBottom());
      // Replace the previous pane's inertia at the new offset, not the old one.
      if (stopFling) fling(0);
      stopFling = false;
    }
  }

  void bind(JSONObject frame, boolean writable) {
    String token =
        frame != null
                && writable
                && frame.optBoolean("wheelEnabled")
                && frame.optBoolean("scrollback")
                && !frame.optString("target").isEmpty()
                && !frame.optString("session").isEmpty()
            ? frame.optString("altScreen")
            : "";
    if (token.equals(alternate)
        && (token.isEmpty()
            || (target.equals(frame.optString("target"))
                && session.equals(frame.optString("session"))))) return;
    cancelGesture();
    removeCallbacks(timeout);
    ticket = null;
    alternate = token;
    if (!token.isEmpty()) {
      target = frame.optString("target");
      session = frame.optString("session");
    }
  }

  void cancelGesture() {
    tracking = false;
    deferred = direction = 0;
    travel = 0;
  }

  @Override
  public boolean dispatchTouchEvent(MotionEvent e) {
    int action = e.getActionMasked();
    if (action == MotionEvent.ACTION_DOWN) {
      cancelGesture();
      tracking = !alternate.isEmpty();
      x = e.getX();
      y = e.getY();
    } else if (action == MotionEvent.ACTION_MOVE && tracking && e.getPointerCount() == 1) {
      float dy = e.getY() - y, dx = e.getX() - x;
      x = e.getX();
      y = e.getY();
      int sign = dy > 0 ? 1 : -1;
      if (Math.abs(dx) > Math.abs(dy) || canScrollVertically(-sign)) {
        travel = direction = deferred = 0;
      } else if (dy != 0) {
        if (dy * travel < 0) travel = 0;
        if (sign != direction) deferred = 0;
        travel += dy;
        if (Math.abs(travel) >= density * (direction == sign ? 64 : 26)) {
          direction = sign;
          travel = 0;
          if (ticket == null) wheel(sign);
          else deferred = sign;
        }
      }
    } else if (action != MotionEvent.ACTION_MOVE || e.getPointerCount() != 1) {
      cancelGesture();
    }
    return super.dispatchTouchEvent(e);
  }

  private void wheel(int sign) {
    ticket = UUID.randomUUID().toString();
    postDelayed(timeout, 3000);
    if (!send.test(
        Link.json(
            "history",
            ticket,
            "wheel",
            sign > 0 ? "up" : "down",
            "target",
            target,
            "session",
            session,
            "altScreen",
            alternate))) complete(false);
  }

  boolean receive(JSONObject reply) {
    if (ticket == null || !ticket.equals(reply.optString("history"))) return false;
    complete(reply.optBoolean("scrolled"));
    return true;
  }

  private void complete(boolean ok) {
    removeCallbacks(timeout);
    ticket = null;
    int next = deferred;
    deferred = 0;
    if (!ok) {
      cancelGesture();
      failed.run();
    } else if (tracking && next != 0 && !canScrollVertically(-next)) wheel(next);
  }

  @Override
  protected void onDetachedFromWindow() {
    bind(null, false);
    super.onDetachedFromWindow();
  }
}
