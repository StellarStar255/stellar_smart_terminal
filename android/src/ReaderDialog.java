package dev.stellar.smartterminal.phone;

import android.app.*;
import android.graphics.Typeface;
import android.os.Bundle;
import android.text.*;
import android.text.style.BackgroundColorSpan;
import android.view.*;
import android.view.inputmethod.EditorInfo;
import android.widget.*;
import java.util.UUID;
import java.util.function.IntConsumer;
import org.json.*;

// A frozen, selectable snapshot. History requests never scroll the remote process.
final class ReaderDialog extends Dialog {
  private final Link link;
  private final String target, session, alternate, snapshot;
  private final boolean history;
  private final IntConsumer resize;
  private final TextView text, heading;
  private final ScrollView page;
  private final Button earlier;
  private String ticket = "", before = "";
  private int size;
  private EditText query;
  private String lastQuery = "";
  private int match = -1;
  private final BackgroundColorSpan highlight = new BackgroundColorSpan(0xff875512);

  ReaderDialog(Activity owner, Link link, JSONObject frame, int size, IntConsumer resize) {
    super(owner, android.R.style.Theme_Material_NoActionBar);
    this.link = link;
    this.size = size;
    this.resize = resize;
    target = frame.optString("target");
    session = frame.optString("session");
    alternate = frame.optString("altScreen");
    history = Screen.history(frame);
    snapshot = frame.optString("screen");
    text = new TextView(owner);
    heading = new TextView(owner);
    page = new ScrollView(owner);
    earlier = button("加载更早的输出", this::load);
  }

  boolean compatible(JSONObject frame) {
    return session.equals(frame.optString("session"))
        && target.equals(frame.optString("target"))
        && alternate.equals(frame.optString("altScreen"))
        && history == Screen.history(frame);
  }

  private Button button(String label, Runnable action) {
    Button b = new Button(getContext(), null, android.R.attr.borderlessButtonStyle);
    b.setText(label);
    b.setMinWidth(0);
    b.setMinimumWidth(0);
    b.setTextColor(0xffffad54);
    b.setOnClickListener(v -> action.run());
    return b;
  }

  protected void onCreate(Bundle state) {
    super.onCreate(state);
    int pad = Math.round(12 * getContext().getResources().getDisplayMetrics().density);
    LinearLayout body = new LinearLayout(getContext());
    body.setOrientation(LinearLayout.VERTICAL);
    body.setBackgroundColor(0xff0b0d12);
    body.setFitsSystemWindows(true);
    LinearLayout bar = new LinearLayout(getContext());
    bar.setGravity(Gravity.CENTER_VERTICAL);
    bar.setBackgroundColor(0xff16191f);
    heading.setPadding(pad, 0, 0, 0);
    heading.setTextSize(16);
    heading.setText(history ? "历史输出" : "当前画面");
    bar.addView(heading, new LinearLayout.LayoutParams(0, -2, 1));
    LinearLayout search = new LinearLayout(getContext());
    search.setGravity(Gravity.CENTER_VERTICAL);
    search.setVisibility(View.GONE);
    query = new EditText(getContext());
    query.setHint("查找已加载的输出");
    query.setSingleLine();
    query.setSaveEnabled(false);
    query.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
    query.setImeOptions(
        EditorInfo.IME_ACTION_SEARCH
            | EditorInfo.IME_FLAG_NO_EXTRACT_UI
            | EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING);
    query.setOnEditorActionListener(
        (v, action, event) -> {
          find(true);
          return true;
        });
    search.addView(query, new LinearLayout.LayoutParams(0, -2, 1));
    search.addView(button("上一个", () -> find(false)));
    search.addView(button("下一个", () -> find(true)));
    bar.addView(
        button(
            "查找",
            () -> {
              if (search.isShown()) {
                query.clearFocus();
                getContext()
                    .getSystemService(android.view.inputmethod.InputMethodManager.class)
                    .hideSoftInputFromWindow(query.getWindowToken(), 0);
                search.setVisibility(View.GONE);
                clearMatch();
              } else {
                search.setVisibility(View.VISIBLE);
                query.requestFocus();
              }
            }));
    bar.addView(button("A−", () -> zoom(-1)));
    bar.addView(button("A+", () -> zoom(1)));
    bar.addView(button("返回", this::dismiss));
    body.addView(bar);
    body.addView(search);
    body.addView(earlier, -1, -2);
    earlier.setVisibility(history ? View.VISIBLE : View.GONE);
    text.setTextSize(size);
    text.setTypeface(Typeface.MONOSPACE);
    text.setTextColor(0xfff4f5fa);
    text.setTextIsSelectable(true);
    text.setLineSpacing(pad / 4f, 1);
    text.setPadding(pad, pad, pad, pad);
    text.setText(snapshot, TextView.BufferType.SPANNABLE);
    page.addView(text);
    body.addView(page, new LinearLayout.LayoutParams(-1, 0, 1));
    setContentView(body);
    if (history) load();
  }

  private void clearMatch() {
    match = -1;
    ((Spannable) text.getText()).removeSpan(highlight);
  }

  private void find(boolean forward) {
    String needle = query.getText().toString();
    Spannable content = (Spannable) text.getText();
    int previous = lastQuery.equals(needle) ? match : -1;
    clearMatch();
    if (needle.isEmpty()) return;
    lastQuery = needle;
    String value = content.toString();
    if (forward) {
      match = value.indexOf(needle, previous + 1);
      if (match < 0) match = value.indexOf(needle);
    } else {
      match = value.lastIndexOf(needle, previous - 1);
      if (match < 0) match = value.lastIndexOf(needle);
    }
    if (match < 0) {
      Toast.makeText(getContext(), "已加载的输出中没有匹配项", Toast.LENGTH_SHORT).show();
      return;
    }
    content.setSpan(highlight, match, match + needle.length(), Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
    page.post(
        () -> {
          Layout layout = text.getLayout();
          if (match >= 0 && layout != null)
            page.scrollTo(
                0, layout.getLineTop(layout.getLineForOffset(match)) - page.getHeight() / 3);
        });
  }

  private void zoom(int delta) {
    size = Math.max(10, Math.min(24, size + delta));
    text.setTextSize(size);
    resize.accept(delta);
  }

  private final Runnable expired = () -> retry("读取超时");

  private void retry(String reason) {
    ticket = "";
    earlier.setText(reason + "，点击重试");
    earlier.setEnabled(true);
  }

  private void load() {
    if (!ticket.isEmpty()) return;
    ticket = UUID.randomUUID().toString();
    earlier.setEnabled(false);
    earlier.setText("正在读取…");
    earlier.postDelayed(expired, 10000);
    if (!link.send(
        Link.json("history", ticket, "before", before, "target", target, "session", session))) {
      earlier.removeCallbacks(expired);
      retry("连接中断");
    }
  }

  void receive(JSONObject data) {
    if (ticket.isEmpty() || !ticket.equals(data.optString("history"))) return;
    earlier.removeCallbacks(expired);
    ticket = "";
    JSONArray rows = data.optJSONArray("rows");
    if (rows == null) {
      if ("busy".equals(data.optString("error"))) retry("电脑正忙");
      else {
        earlier.setText("历史已变化或不可用，请返回后重试");
        earlier.setEnabled(false);
      }
      return;
    }
    StringBuilder chunk = new StringBuilder();
    for (int i = 0; i < rows.length(); i++) {
      if (i > 0) chunk.append('\n');
      chunk.append(rows.optString(i));
    }
    boolean first = before.isEmpty();
    int oldHeight = text.getHeight(), y = page.getScrollY();
    if (!first) chunk.append('\n').append(text.getText());
    clearMatch();
    text.setText(chunk, TextView.BufferType.SPANNABLE);
    page.post(() -> page.scrollTo(0, first ? text.getHeight() : y + text.getHeight() - oldHeight));
    before = data.optString("before");
    boolean limit = chunk.length() >= 512 * 1024;
    earlier.setEnabled(!limit && !before.isEmpty());
    earlier.setText(limit ? "已达本次阅读上限" : before.isEmpty() ? "已到最早的输出" : "加载更早的输出");
  }

  protected void onStop() {
    earlier.removeCallbacks(expired);
    ticket = "";
    super.onStop();
  }
}
