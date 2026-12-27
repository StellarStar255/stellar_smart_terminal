package dev.stellar.smartterminal.phone;

import android.app.*;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.content.res.Configuration;
import android.os.Bundle;
import android.view.KeyEvent;
import android.view.inputmethod.*;
import java.util.*;
import org.json.JSONObject;

public final class Checks extends Instrumentation {
  public static final class Host extends Activity {}

  public void onCreate(Bundle args) {
    super.onCreate(args);
    start();
  }

  private void check(boolean ok, String message) {
    if (!ok) throw new AssertionError(message);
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
      Activity host =
          startActivitySync(
              new Intent(getTargetContext(), Host.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
      List<String> sent = new ArrayList<>();
      Throwable[] error = {null};
      runOnMainSync(
          () -> {
            try {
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
