package dev.stellar.smartterminal.phone;

import android.text.*;
import android.text.style.*;
import org.json.*;

final class Screen {
  static String program(JSONObject frame, String previous) {
    String hint = frame.optString("inputProgram");
    if (!hint.isEmpty()) return hint;
    String text = frame.optString("screen");
    int cursor = frame.optInt("cursor", -1);
    if (cursor < 0 || cursor > text.length()) return previous;
    int from = text.lastIndexOf('\n', cursor - 1) + 1;
    String visible = text.substring(from, Math.min(text.length(), cursor + 800));
    String line = visible.split("\n", 2)[0].trim();
    if (line.startsWith("›")
        && (line.contains("Ask Codex")
            || visible.contains("for agents")
            || visible.contains("for shortcuts")
            || visible.contains("context left")
            || (visible.contains("GPT-") && visible.contains(" · ")))) return "codex";
    if (line.startsWith("❯") || line.startsWith(">")) {
      if (visible.contains("shift+tab to cycle")
          || visible.contains("bypass permissions")
          || (visible.contains("───") && visible.contains("? for shortcuts"))) return "claude";
      if (line.contains("Type your message") && visible.contains("gemini-")) return "gemini";
    }
    return "shell";
  }

  static boolean chat(String program) {
    return program.matches("codex|claude|gemini|opencode|agy");
  }

  static boolean history(JSONObject frame) {
    return frame.optBoolean("scrollback")
        && frame.optString("altScreen").isEmpty()
        && !frame.optString("session").isEmpty()
        && !frame.optString("target").isEmpty();
  }

  static boolean sameOutput(JSONObject old, JSONObject next) {
    return old != null
        && old.optInt("cursor", -1) == next.optInt("cursor", -1)
        && old.optString("screen").equals(next.optString("screen"))
        && old.optString("colors").equals(next.optString("colors"));
  }

  static CharSequence render(JSONObject frame) {
    String raw = frame.optString("screen");
    SpannableStringBuilder s = new SpannableStringBuilder(raw);
    JSONArray colors = frame.optJSONArray("colors");
    int row = 0, offset = 0;
    for (int i = 0; colors != null && i < colors.length() && i < 1024; i++) {
      JSONArray run = colors.optJSONArray(i);
      if (run == null) continue;
      int start = run.optInt(0, -1), len = run.optInt(1, -1);
      if (run.length() == 2) {
        while (row < start && offset < raw.length()) {
          int next = raw.indexOf('\n', offset);
          offset = next < 0 ? raw.length() : next + 1;
          row++;
        }
        int end = raw.indexOf('\n', offset);
        if (offset < raw.length() && row == start)
          s.setSpan(
              new BackgroundColorSpan(len | 0xff000000),
              offset,
              end < 0 ? raw.length() : end + 1,
              Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
        continue;
      }
      if (start < 0 || len <= 0 || len > raw.length() - start) continue;
      int fg = run.optInt(2, -1), bg = run.optInt(3, -1);
      if (fg >= 0) s.setSpan(new ForegroundColorSpan(fg | 0xff000000), start, start + len, 33);
      if (bg >= 0) s.setSpan(new BackgroundColorSpan(bg | 0xff000000), start, start + len, 33);
    }
    int cursor = frame.optInt("cursor", -1);
    if (cursor >= 0 && cursor <= s.length()) {
      s.insert(cursor, "▏");
      s.setSpan(new ForegroundColorSpan(0xffffaa50), cursor, cursor + 1, 33);
    }
    return s;
  }
}
