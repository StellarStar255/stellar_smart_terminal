package dev.stellar.smartterminal.phone;

import android.app.*;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.content.res.Configuration;
import android.os.Bundle;
import android.text.Layout;
import android.text.SpannableString;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;
import android.view.inputmethod.*;
import android.widget.LinearLayout;
import android.widget.TextView;
import java.util.*;
import org.json.JSONArray;
import org.json.JSONObject;

public final class Checks extends Instrumentation {
  public static final class Host extends Activity {}

  private boolean gesturesOnly;

  public void onCreate(Bundle args) {
    gesturesOnly = args != null && "true".equals(args.getString("gesturesOnly"));
    super.onCreate(args);
    start();
  }

  private void check(boolean ok, String message) {
    if (!ok) throw new AssertionError(message);
  }

  private void touch(PaneList list, int action, int y) {
    long now = android.os.SystemClock.uptimeMillis();
    MotionEvent event = MotionEvent.obtain(now, now, action, 40, y, 0);
    list.dispatchTouchEvent(event);
    event.recycle();
  }

  private void checkScroll(android.content.Context host) {
    List<JSONObject> requests = new ArrayList<>();
    int[] failures = {0};
    TerminalScroll page = new TerminalScroll(host, requests::add, () -> failures[0]++);
    float dp = host.getResources().getDisplayMetrics().density;
    int size = (int) (300 * dp);
    View content = new View(host);
    content.setMinimumHeight(size);
    page.addView(content, size, size);
    int exact = View.MeasureSpec.makeMeasureSpec(size, View.MeasureSpec.EXACTLY);
    page.measure(exact, exact);
    page.layout(0, 0, size, size);
    JSONObject frame =
        Link.json(
            "target",
            "pine",
            "session",
            "orchard",
            "altScreen",
            "trees",
            "wheelEnabled",
            true,
            "scrollback",
            true);
    long now = android.os.SystemClock.uptimeMillis();
    class Finger {
      void send(int action, int y) {
        MotionEvent event = MotionEvent.obtain(now, now + 16, action, 30, y * dp, 0);
        page.dispatchTouchEvent(event);
        event.recycle();
      }

      void start() {
        send(MotionEvent.ACTION_DOWN, 120);
      }

      void move(int y) {
        send(MotionEvent.ACTION_MOVE, y);
      }

      void end() {
        send(MotionEvent.ACTION_CANCEL, 0);
      }

      boolean reply(int i, boolean ok) {
        return page.receive(
            Link.json("history", requests.get(i).optString("history"), "scrolled", ok));
      }
    }
    Finger f = new Finger();
    page.bind(frame, false);
    f.start();
    f.move(200);
    f.end();
    page.bind(frame, true);
    f.start();
    f.move(130);
    check(requests.isEmpty(), "read only or tap");
    f.move(165);
    f.move(240);
    check(
        requests.size() == 1
            && "up".equals(requests.get(0).optString("wheel"))
            && "trees".equals(requests.get(0).optString("altScreen")),
        "first bounded wheel");
    f.move(160);
    check(
        f.reply(0, true)
            && requests.size() == 2
            && "down".equals(requests.get(1).optString("wheel")),
        "reverse while pending");
    f.move(70);
    f.end();
    check(f.reply(1, true) && requests.size() == 2, "no backlog");
    f.start();
    f.move(50);
    page.bind(null, false);
    page.bind(frame, true);
    f.move(200);
    f.end();
    check(requests.size() == 3 && !f.reply(2, true), "old gesture and acknowledgement");
    content.setMinimumHeight(size * 3);
    content.requestLayout();
    page.fling(4000);
    page.followNextLayout(true);
    page.measure(exact, exact);
    page.layout(0, 0, size, size);
    page.computeScroll();
    check(page.getScrollY() == size * 2, "new pane at bottom before first draw");
    page.scrollTo(0, size);
    page.requestLayout();
    page.measure(exact, exact);
    page.layout(0, 0, size, size);
    check(page.getScrollY() == size, "ordinary layout keeps reading position");
    check(page.canScrollVertically(-1) && page.canScrollVertically(1), "middle of long screen");
    f.start();
    f.move(165);
    f.move(200);
    f.end();
    check(requests.size() == 3 && page.getScrollY() < size, "native pan first");
    page.scrollTo(0, 0);
    f.start();
    f.move(200);
    check(requests.size() == 4 && f.reply(3, false) && failures[0] == 1, "edge and rejection");
    f.end();
  }

  private void checkPicker(Activity host) {
    List<JSONObject> panes = new ArrayList<>();
    for (String name : new String[] {"Fir", "Apple", "Pear", "Plum", "Pine"}) {
      panes.add(
          Link.json(
              "id",
              name,
              "name",
              "Garden · " + name + " · 1",
              "project",
              name.equals("Pine") ? "Forest" : "Orchard"));
    }
    List<String> picked = new ArrayList<>();
    PanePicker picker = new PanePicker(host, panes, "Apple", picked::add);
    picker.show();
    android.view.ViewGroup body =
        (android.view.ViewGroup)
            ((android.view.ViewGroup) picker.findViewById(android.R.id.content)).getChildAt(0);
    android.widget.ListView list =
        (android.widget.ListView) body.getChildAt(body.getChildCount() - 1);
    android.widget.EditText search = (android.widget.EditText) body.getChildAt(1);
    check(list.getCount() == 5, "shared terminals");
    search.setText("absent");
    check(list.getCount() == 0, "empty search");
    search.setText("forest");
    check(list.getCount() == 1, "project filter");
    list.performItemClick(list.getAdapter().getView(0, null, list), 0, 0);
    check(picked.equals(Collections.singletonList("Pine")), "filtered target identity");
    check(!picker.isShowing(), "picker dismissed");
  }

  private void checkBottom(android.content.Context host) {
    TextView view = new TextView(host);
    view.setLayoutParams(new LinearLayout.LayoutParams(1200, 1200));
    view.setOnTouchListener(new BottomHint());
    view.setPadding(18, 14, 18, 14);
    int[] clicks = {0};
    String badge = "↓ Back to bottom · esc";
    BottomHint.mark(new SpannableString(""), "codex", () -> clicks[0]++);
    SpannableString text =
        new SpannableString("🌲 Pine  " + badge + "\n   New activity · " + badge + "\n› ");
    BottomHint.mark(text, "codex", () -> clicks[0]++);
    view.setText(text);
    int width = View.MeasureSpec.makeMeasureSpec(1200, View.MeasureSpec.EXACTLY);
    view.measure(width, width);
    view.layout(0, 0, 1200, 1200);
    Layout layout = view.getLayout();
    int offset = text.toString().lastIndexOf("bottom");
    int line = layout.getLineForOffset(offset);
    float x = layout.getPrimaryHorizontal(offset) + view.getTotalPaddingLeft();
    float y = layout.getLineBaseline(line) + view.getTotalPaddingTop();
    long now = android.os.SystemClock.uptimeMillis();
    class Finger {
      void send(int action, float top) {
        MotionEvent event = MotionEvent.obtain(now, now + 25, action, x, top, 0);
        view.dispatchTouchEvent(event);
        event.recycle();
      }
    }
    Finger finger = new Finger();
    finger.send(MotionEvent.ACTION_DOWN, y);
    finger.send(MotionEvent.ACTION_UP, y);
    check(clicks[0] == 1, "tap footer");
    finger.send(MotionEvent.ACTION_DOWN, y);
    finger.send(MotionEvent.ACTION_MOVE, y + 180);
    finger.send(MotionEvent.ACTION_UP, y);
    finger.send(MotionEvent.ACTION_DOWN, y);
    finger.send(MotionEvent.ACTION_CANCEL, y);
    finger.send(MotionEvent.ACTION_UP, y);
    float prose = layout.getLineBaseline(0) + view.getTotalPaddingTop();
    finger.send(MotionEvent.ACTION_DOWN, prose);
    finger.send(MotionEvent.ACTION_UP, prose);
    finger.send(MotionEvent.ACTION_DOWN, y);
    SpannableString shell = new SpannableString(text.toString());
    BottomHint.mark(shell, "shell", () -> clicks[0]++);
    view.setText(shell);
    finger.send(MotionEvent.ACTION_UP, y);
    finger.send(MotionEvent.ACTION_DOWN, y);
    finger.send(MotionEvent.ACTION_UP, y);
    check(clicks[0] == 1, "drag, cancel, prose, replaced frame or plain shell sent Escape");
  }

  private void checkPanes(Activity host) {
    android.content.SharedPreferences prefs = host.getSharedPreferences("order-check", 0);
    prefs.edit().clear().apply();
    PaneOrder order = new PaneOrder(prefs, "garden");
    LinearLayout rows = new LinearLayout(host);
    rows.setOrientation(LinearLayout.VERTICAL);
    PaneList list = new PaneList(rows, order::save);
    rows.addView(new View(host), 200, 40);
    List<String> clicks = new ArrayList<>();
    for (String session : Arrays.asList("pine", "elm", "ash")) {
      View v = new View(host);
      v.setLayoutParams(new LinearLayout.LayoutParams(200, 80));
      v.setOnClickListener(view -> clicks.add(session));
      list.addPane(v, session);
    }
    host.setContentView(list);
    list.measure(
        View.MeasureSpec.makeMeasureSpec(200, View.MeasureSpec.EXACTLY),
        View.MeasureSpec.makeMeasureSpec(320, View.MeasureSpec.EXACTLY));
    list.layout(0, 0, 200, 320);
    JSONArray panes = new JSONArray();
    for (String id : Arrays.asList("pine", "elm", "ash", "lime"))
      panes.put(Link.json("id", "new-" + id, "session", id, "name", "Shell"));
    for (int action : new int[] {MotionEvent.ACTION_CANCEL, MotionEvent.ACTION_UP}) {
      touch(list, MotionEvent.ACTION_DOWN, 80);
      check(rows.getChildAt(1).performLongClick(), "start pane drag");
      touch(list, MotionEvent.ACTION_MOVE, 240);
      touch(list, action, 240);
      check(clicks.isEmpty(), "drag selected pane");
      check(
          order
              .sorted(panes)
              .get(0)
              .optString("session")
              .equals(action == MotionEvent.ACTION_UP ? "elm" : "pine"),
          "cancel or drop");
    }
    List<JSONObject> loaded = new PaneOrder(prefs, "garden").sorted(panes);
    check(
        loaded.get(2).optString("id").equals("new-pine")
            && loaded.get(3).optString("id").equals("new-lime"),
        "reconnect and append");
    panes.remove(1);
    check(order.sorted(panes).get(0).optString("session").equals("ash"), "closed pane");
    check(
        new PaneOrder(prefs, "library").sorted(panes).get(0).optString("session").equals("pine"),
        "separate computers");
  }

  public void onStart() {
    Bundle report = new Bundle();
    try {
      check(Link.local("192.168.0.2") && Link.local("100.70.1.2") && Link.local("::1"), "local");
      check(
          !Link.local("203.0.113.2")
              && !Link.local("example.invalid")
              && !Link.local("127.0.0.1@other.invalid")
              && !Link.local("100.128.1.2"),
          "reject external");
      JSONObject frame = Link.json("screen", "🌱\n› Ask Codex to do anything", "cursor", 5);
      check(Screen.chat(Screen.program(frame, "shell")), "AI prompt");
      frame.put("inputProgram", "editor");
      check(!Screen.chat(Screen.program(frame, "codex")), "foreground override");
      frame.remove("inputProgram");
      frame.put("screen", "› Ask Codex to do anything\n$ ");
      frame.put("cursor", frame.getString("screen").length());
      check(!Screen.chat(Screen.program(frame, "codex")), "old transcript");
      JSONObject view = Link.json("screen", "Pine", "target", "pine", "session", "garden");
      check(!Screen.history(view), "history requires permission");
      view.put("scrollback", true);
      check(Screen.history(view), "history enabled");
      view.put("altScreen", "editor");
      check(!Screen.history(view), "no history for alternate screen");
      JSONObject next = new JSONObject(view.toString());
      next.put("control", true);
      check(Screen.sameOutput(view, next), "permission-only change");
      next.put("cursor", 2);
      check(!Screen.sameOutput(view, next), "cursor change");
      next.remove("cursor");
      next.put("colors", new org.json.JSONArray("[[0,1,1,0]]"));
      check(!Screen.sameOutput(view, next), "color change");
      int landscape = Configuration.ORIENTATION_LANDSCAPE;
      int portrait = Configuration.ORIENTATION_PORTRAIT;
      check(
          Rotation.request(0, portrait) == ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED,
          "follow system");
      check(
          Rotation.request(1, portrait) == ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE,
          "switch to landscape");
      check(
          Rotation.request(2, landscape) == ActivityInfo.SCREEN_ORIENTATION_PORTRAIT,
          "switch to portrait");
      check(
          Rotation.request(1, landscape) == ActivityInfo.SCREEN_ORIENTATION_LOCKED
              && Rotation.request(2, portrait) == ActivityInfo.SCREEN_ORIENTATION_LOCKED,
          "keep current rotation");
      Throwable[] error = {null};
      runOnMainSync(
          () -> {
            try {
              android.content.Context context =
                  new android.view.ContextThemeWrapper(
                      getTargetContext(), android.R.style.Theme_Material);
              checkBottom(context);
              checkScroll(context);
            } catch (Throwable e) {
              error[0] = e;
            }
          });
      if (error[0] != null) throw error[0];
      if (gesturesOnly) {
        report.putString("gestures", "PASS");
        finish(Activity.RESULT_OK, report);
        return;
      }
      Activity host =
          startActivitySync(
              new Intent(getTargetContext(), Host.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
      List<String> sent = new ArrayList<>();
      runOnMainSync(
          () -> {
            try {
              checkPanes(host);
              checkPicker(host);
              LiveInput field = new LiveInput(host, (type, text) -> sent.add(type + " " + text));
              host.setContentView(field);
              field.requestFocus();
              InputConnection input = field.onCreateInputConnection(new EditorInfo());
              input.setComposingText("ni", 1);
              input.setComposingText("nihao", 1);
              check(sent.isEmpty(), "composition leaked");
              input.commitText("你好", 1);
              input.finishComposingText();
              input.deleteSurroundingText(1, 0);
              input.commitText("🌱", 1);
              input.performEditorAction(EditorInfo.IME_ACTION_SEND);
              check(
                  sent.equals(Arrays.asList("text 你好", "key backspace", "text 🌱", "key return")),
                  sent.toString());
              if (android.os.Build.VERSION.SDK_INT >= 33) {
                input.commitText("花", 1, new TextAttribute.Builder().build());
                check(sent.size() == 5 && sent.get(4).equals("text 花"), "modern commit");
              }
              sent.clear();
              for (int code :
                  new int[] {
                    KeyEvent.KEYCODE_TAB,
                    KeyEvent.KEYCODE_DPAD_LEFT,
                    KeyEvent.KEYCODE_DPAD_UP,
                    KeyEvent.KEYCODE_DPAD_RIGHT,
                    KeyEvent.KEYCODE_DPAD_DOWN,
                    KeyEvent.KEYCODE_ESCAPE,
                    KeyEvent.KEYCODE_R,
                    KeyEvent.KEYCODE_NUMPAD_ENTER
                  }) {
                field.dispatchKeyEvent(new KeyEvent(KeyEvent.ACTION_DOWN, code));
                field.dispatchKeyEvent(new KeyEvent(KeyEvent.ACTION_UP, code));
              }
              check(
                  sent.equals(
                      Arrays.asList(
                          "key tab",
                          "key left",
                          "key up",
                          "key right",
                          "key down",
                          "key escape",
                          "text r",
                          "key return")),
                  sent.toString());
              input.setComposingText("hua", 1);
              field.dispatchKeyEvent(
                  new KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_LEFT));
              check(sent.size() == 8, "IME navigation leaked");
              field.resetInput();
              field.requestFocus();
              int count = sent.size();
              input.commitText("late", 1);
              input.performEditorAction(EditorInfo.IME_ACTION_SEND);
              check(sent.size() == count, "stale input");
            } catch (Throwable e) {
              error[0] = e;
            }
          });
      if (error[0] != null) throw error[0];
      report.putString("checks", "PASS");
      finish(Activity.RESULT_OK, report);
    } catch (Throwable t) {
      report.putString("failure", t.toString());
      finish(Activity.RESULT_CANCELED, report);
    }
  }
}
