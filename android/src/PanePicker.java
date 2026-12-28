package dev.stellar.smartterminal.phone;

import android.app.*;
import android.graphics.*;
import android.graphics.drawable.GradientDrawable;
import android.text.*;
import android.view.*;
import android.widget.*;
import java.util.*;
import java.util.function.Consumer;
import org.json.JSONObject;

/** The order comes from the sidebar. A filter never changes the selected pane's identity. */
final class PanePicker extends Dialog {
  private static final int INK = 0xfff5f6fa,
      SUB = 0xffaeb5c3,
      GOLD = 0xffffb45f,
      PANEL = 0xff171a21;
  private final ArrayList<JSONObject> matches = new ArrayList<>();
  private final String current;
  private final ListView list;
  private final TextView empty;
  private final BaseAdapter adapter =
      new BaseAdapter() {
        public int getCount() {
          return matches.size();
        }

        public JSONObject getItem(int i) {
          return matches.get(i);
        }

        public long getItemId(int i) {
          return i;
        }

        public View getView(int i, View recycled, ViewGroup parent) {
          Row row = recycled instanceof Row ? (Row) recycled : new Row();
          row.bind(getItem(i));
          return row;
        }
      };

  private int dp(int value) {
    return Math.round(value * getContext().getResources().getDisplayMetrics().density);
  }

  private GradientDrawable fill(int color, int radius) {
    GradientDrawable d = new GradientDrawable();
    d.setColor(color);
    d.setCornerRadius(dp(radius));
    return d;
  }

  private TextView text(String value, int size, int color) {
    TextView v = new TextView(getContext());
    v.setText(value);
    v.setTextSize(size);
    v.setTextColor(color);
    v.setSingleLine();
    v.setEllipsize(TextUtils.TruncateAt.END);
    return v;
  }

  PanePicker(Activity activity, List<JSONObject> panes, String target, Consumer<String> select) {
    super(activity);
    current = target;
    requestWindowFeature(Window.FEATURE_NO_TITLE);
    LinearLayout body = new LinearLayout(getContext());
    body.setOrientation(LinearLayout.VERTICAL);
    body.setPadding(dp(10), dp(8), dp(10), dp(12));
    body.setBackground(fill(PANEL, 23));
    LinearLayout header = new LinearLayout(getContext());
    header.setGravity(Gravity.CENTER_VERTICAL);
    header.setPadding(dp(10), 0, 0, 0);
    TextView title = text("切换终端", 20, INK);
    title.setTypeface(Typeface.DEFAULT_BOLD);
    header.addView(title);
    TextView count = text("  " + panes.size(), 15, SUB);
    header.addView(count, new LinearLayout.LayoutParams(0, -2, 1));
    TextView close = text("×", 25, SUB);
    close.setGravity(Gravity.CENTER);
    close.setContentDescription("关闭");
    close.setOnClickListener(v -> dismiss());
    header.addView(close, dp(48), dp(48));
    body.addView(header);
    list = new ListView(getContext());
    list.setDivider(null);
    list.setAdapter(adapter);
    list.setDrawSelectorOnTop(true);
    list.setOnItemClickListener(
        (parent, v, i, id) -> {
          String key = matches.get(i).optString("id");
          dismiss();
          if (!current.equals(key)) select.accept(key);
        });
    empty = text("没有匹配的终端", 15, SUB);
    empty.setGravity(Gravity.CENTER);
    if (panes.size() >= 5) {
      EditText search = new EditText(getContext());
      search.setSingleLine();
      search.setTextSize(15);
      search.setTextColor(INK);
      search.setHint("搜索终端或项目");
      search.setHintTextColor(SUB);
      search.setBackground(fill(0xff252a34, 13));
      search.setPadding(dp(14), 0, dp(14), 0);
      LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(46));
      lp.setMargins(dp(6), dp(4), dp(6), dp(10));
      body.addView(search, lp);
      search.addTextChangedListener(
          new TextWatcher() {
            public void beforeTextChanged(CharSequence s, int a, int b, int c) {}

            public void onTextChanged(CharSequence s, int a, int b, int c) {}

            public void afterTextChanged(Editable s) {
              filter(panes, s.toString());
            }
          });
    }
    body.addView(empty, -1, dp(72));
    body.addView(list, new LinearLayout.LayoutParams(-1, -2, 1));
    setContentView(body);
    Window w = getWindow();
    w.setBackgroundDrawableResource(android.R.color.transparent);
    w.setDimAmount(.56f);
    w.setSoftInputMode(
        WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN
            | WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
    setCanceledOnTouchOutside(true);
    filter(panes, "");
  }

  protected void onStart() {
    super.onStart();
    int width = getContext().getResources().getConfiguration().screenWidthDp;
    getWindow().setLayout(dp(Math.min(width - 24, 540)), -2);
  }

  private void filter(List<JSONObject> panes, String query) {
    matches.clear();
    String term = query.trim().toLowerCase(Locale.ROOT);
    int position = 0;
    for (JSONObject pane : panes) {
      String label = pane.optString("name") + " " + pane.optString("project");
      if (!label.toLowerCase(Locale.ROOT).contains(term)) continue;
      if (current.equals(pane.optString("id"))) position = matches.size();
      matches.add(pane);
    }
    empty.setVisibility(matches.isEmpty() ? View.VISIBLE : View.GONE);
    adapter.notifyDataSetChanged();
    list.setSelection(term.isEmpty() ? Math.max(0, position - 1) : 0);
  }

  private final class Row extends LinearLayout {
    final TextView title = text("", 16, INK), info = text("", 13, SUB), status = text("", 12, GOLD);
    final View dot = new View(PanePicker.this.getContext());

    Row() {
      super(PanePicker.this.getContext());
      setGravity(Gravity.CENTER_VERTICAL);
      setPadding(dp(14), dp(12), dp(12), dp(12));
      setMinimumHeight(dp(64));
      addView(dot, dp(8), dp(8));
      LinearLayout labels = new LinearLayout(getContext());
      labels.setOrientation(VERTICAL);
      labels.setPadding(dp(12), 0, dp(8), 0);
      title.setTypeface(Typeface.DEFAULT_BOLD);
      title.setSingleLine(false);
      title.setMaxLines(2);
      info.setEllipsize(TextUtils.TruncateAt.MIDDLE);
      info.setPadding(0, dp(3), 0, 0);
      labels.addView(title);
      labels.addView(info);
      addView(labels, new LinearLayout.LayoutParams(0, -2, 1));
      status.setPadding(dp(8), dp(4), dp(8), dp(4));
      addView(status);
    }

    void bind(JSONObject pane) {
      boolean active = current.equals(pane.optString("id"));
      boolean waiting = "waiting".equals(pane.optString("state"));
      boolean unread = "1".equals(pane.optString("unread"));
      String name = pane.optString("name"), project = pane.optString("project").trim();
      // Desktop labels end in tab and split. Keep the window as context.
      int last = name.lastIndexOf(" · "), split = name.lastIndexOf(" · ", last - 1);
      String window = split > 0 ? name.substring(0, split) : "";
      title.setText(split > 0 ? name.substring(split + 3) : name);
      title.setTextColor(active ? GOLD : INK);
      String detail =
          project.isEmpty()
              ? window
              : window.isEmpty() || window.equals(project) ? project : project + "  ·  " + window;
      info.setText(detail);
      info.setVisibility(detail.isEmpty() ? GONE : VISIBLE);
      int color = active ? GOLD : waiting ? 0xffffd66e : unread ? 0xff60d4af : 0xff687181;
      dot.setBackground(fill(color, 4));
      setBackground(active ? fill(0xff382c22, 15) : null);
      status.setText(active ? "✓ 当前" : waiting ? "待操作" : unread ? "新输出" : "");
      status.setVisibility(active || waiting || unread ? VISIBLE : GONE);
      status.setTextColor(color);
      status.setBackground(fill((color & 0xffffff) | 0x1a000000, 9));
    }
  }
}
