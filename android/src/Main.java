package dev.stellar.smartterminal.phone;

import static dev.stellar.smartterminal.phone.Link.json;

import android.Manifest;
import android.app.*;
import android.content.*;
import android.content.pm.PackageManager;
import android.graphics.*;
import android.graphics.drawable.GradientDrawable;
import android.os.*;
import android.text.*;
import android.view.*;
import android.view.inputmethod.InputMethodManager;
import android.widget.*;
import java.util.*;
import org.json.*;

public final class Main extends Activity implements Link.Events {
  private static final int BG = 0xff0b0d12,
      PANEL = 0xff16191f,
      CARD = 0xff242830,
      TEXT = 0xfff4f5fa,
      MUTED = 0xffa5acbc,
      GOLD = 0xffffad54,
      GREEN = 0xff60d4af;
  private final Handler timer = new Handler(Looper.getMainLooper());
  private final Map<String, String> drafts = new HashMap<>();
  private final ArrayDeque<JSONObject> queue = new ArrayDeque<>();
  private Link link;
  private Vault vault;
  private SharedPreferences prefs;
  private LinearLayout root, controls, shortcuts;
  private TextView title, status, output, mode, send, paste, ownership, badge;
  private ScrollView scroll;
  private EditText draft;
  private LiveInput live;
  private TextView photo;
  private Link pickerLink;
  private String pickerKey;
  private Photo selected;
  private boolean preparing;
  private final java.util.concurrent.ExecutorService worker =
      java.util.concurrent.Executors.newSingleThreadExecutor();
  private JSONObject frame, pending;
  private String target = "", session = "", program = "", selecting = "", draftKey = "";
  private boolean chat, writable, submitting, execute, visible;

  private int dp(int value) {
    return Math.round(value * getResources().getDisplayMetrics().density);
  }

  private LinearLayout box(boolean vertical, int color, int pad) {
    LinearLayout l = new LinearLayout(this);
    l.setOrientation(vertical ? LinearLayout.VERTICAL : LinearLayout.HORIZONTAL);
    l.setGravity(Gravity.CENTER_VERTICAL);
    l.setBackgroundColor(color);
    l.setPadding(dp(pad), dp(pad), dp(pad), dp(pad));
    return l;
  }

  private LinearLayout.LayoutParams flex(boolean vertical) {
    return new LinearLayout.LayoutParams(vertical ? -1 : 0, vertical ? 0 : -2, 1);
  }

  private TextView label(String text, int size, int color) {
    TextView v = new TextView(this);
    v.setText(text);
    v.setTextSize(size);
    v.setTextColor(color);
    return v;
  }

  private void round(View view, int color) {
    GradientDrawable bg = new GradientDrawable();
    bg.setColor(color);
    bg.setCornerRadius(dp(13));
    view.setBackground(bg);
  }

  private TextView button(String text, boolean primary, Runnable action) {
    TextView v = label(text, 15, primary ? BG : TEXT);
    round(v, primary ? GOLD : CARD);
    v.setTypeface(Typeface.DEFAULT_BOLD);
    v.setGravity(Gravity.CENTER);
    v.setMinWidth(dp(42));
    v.setMinHeight(dp(44));
    v.setPadding(dp(10), dp(6), dp(10), dp(6));
    v.setOnClickListener(view -> action.run());
    v.setFocusable(true);
    LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-2, -2);
    lp.setMargins(dp(2), dp(3), dp(2), dp(3));
    v.setLayoutParams(lp);
    return v;
  }

  private void notice(String text) {
    Toast.makeText(this, text, Toast.LENGTH_LONG).show();
  }

  private void confirm(String text, Runnable action) {
    new AlertDialog.Builder(this)
        .setMessage(text)
        .setNegativeButton("取消", null)
        .setPositiveButton("确认", (dialog, id) -> action.run())
        .show();
  }

  protected void onCreate(Bundle state) {
    super.onCreate(state);
    vault = new Vault(this);
    prefs = getSharedPreferences("modes", MODE_PRIVATE);
    root = box(true, BG, 0);
    root.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS);
    if (Build.VERSION.SDK_INT >= 30) {
      getWindow().setDecorFitsSystemWindows(false);
      root.setOnApplyWindowInsetsListener(
          (v, insets) -> {
            Insets edges =
                insets.getInsets(
                    WindowInsets.Type.systemBars()
                        | WindowInsets.Type.ime()
                        | WindowInsets.Type.displayCutout());
            v.setPadding(edges.left, edges.top, edges.right, edges.bottom);
            return WindowInsets.CONSUMED;
          });
    }
    setContentView(root);
    home("");
  }

  protected void onStart() {
    super.onStart();
    visible = true;
    timer.removeCallbacks(background);
  }

  private final Runnable background =
      () -> {
        if (!visible && link != null) home("已暂停连接");
      };

  protected void onStop() {
    visible = false;
    timer.postDelayed(background, 30000);
    super.onStop();
  }

  protected void onDestroy() {
    timer.removeCallbacksAndMessages(null);
    if (link != null) link.close();
    worker.shutdownNow();
    super.onDestroy();
  }

  public void onBackPressed() {
    if (link != null) home("");
    else super.onBackPressed();
  }

  private void saveDraft() {
    if (draft == null || draftKey.isEmpty()) return;
    if (draft.length() == 0) drafts.remove(draftKey);
    else drafts.put(draftKey, draft.getText().toString());
  }

  private void home(String message) {
    saveDraft();
    if (live != null) {
      live.resetInput();
      live = null;
    }
    if (link != null) link.close();
    timer.removeCallbacks(timeout);
    if (pending != null) message = "发送结果未知，请检查电脑后再试";
    link = null;
    frame = pending = null;
    draft = null;
    queue.clear();
    writable = submitting = false;
    session = target = program = selecting = draftKey = "";
    selected = null;
    pickerLink = null;
    preparing = false;
    root.removeAllViews();
    ScrollView page = new ScrollView(this);
    LinearLayout body = box(true, BG, 24);
    page.addView(body);
    root.addView(page, -1, -1);
    TextView mark = label("›_", 28, GOLD);
    mark.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
    mark.setGravity(Gravity.CENTER);
    round(mark, CARD);
    body.addView(mark, dp(66), dp(66));
    TextView heading = label("Stellar Terminal", 29, TEXT);
    heading.setTypeface(Typeface.DEFAULT_BOLD);
    heading.setPadding(0, dp(20), 0, dp(6));
    body.addView(heading);
    status = label(message.isEmpty() ? "打开电脑端的手机共享，扫描一次性二维码。" : message, 16, MUTED);
    status.setPadding(0, 0, 0, dp(22));
    body.addView(status);
    body.addView(button("扫描二维码", true, this::scan), -1, dp(54));
    body.addView(button("粘贴配对信息", false, this::manual), -1, dp(48));
    String[] pins = vault.pins();
    if (pins.length > 0) {
      TextView section = label("已配对的电脑", 15, GREEN);
      section.setPadding(0, dp(28), 0, dp(10));
      body.addView(section);
    }
    for (String pin : pins) {
      LinearLayout row = box(false, BG, 2);
      String name = "配对已失效";
      try {
        JSONObject item = new JSONObject(vault.read(pin));
        name = item.getString("host") + " · " + item.getInt("port");
      } catch (Exception ignored) {
      }
      row.addView(
          button(
              name,
              false,
              () -> {
                try {
                  connect(vault.read(pin), true);
                } catch (Exception e) {
                  notice("请重新扫码");
                }
              }),
          flex(false));
      row.addView(
          button(
              "移除",
              false,
              () ->
                  confirm(
                      "仅移除此手机上的配对记录？",
                      () -> {
                        vault.remove(pin);
                        home("");
                      })));
      body.addView(row);
    }
  }

  private void scan() {
    if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED)
      requestPermissions(new String[] {Manifest.permission.CAMERA}, 1);
    else startActivityForResult(new Intent(this, Scanner.class), 2);
  }

  public void onRequestPermissionsResult(int id, String[] permissions, int[] results) {
    super.onRequestPermissionsResult(id, permissions, results);
    if (id == 1 && results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) scan();
    else notice("扫码需要摄像头权限，也可以粘贴配对信息");
  }

  protected void onActivityResult(int request, int result, Intent data) {
    super.onActivityResult(request, result, data);
    if (request == 3 && result == RESULT_OK && data != null && data.getData() != null) {
      final Link original = pickerLink;
      final String key = pickerKey;
      if (original == null || link != original || !draftKey.equals(key)) return;
      preparing = true;
      refresh();
      worker.execute(
          () -> {
            Photo decoded = null;
            try {
              decoded = new Photo(getContentResolver(), data.getData());
            } catch (Exception ignored) {
            }
            Photo item = decoded;
            runOnUiThread(
                () -> {
                  if (link != original) return;
                  preparing = false;
                  if (!draftKey.equals(key)
                      || !writable
                      || !frame.optBoolean("images")
                      || pending != null) {
                    notice("终端状态已变化，未粘贴图片");
                    refresh();
                    return;
                  }
                  if (item == null) {
                    notice("无法读取图片");
                    refresh();
                    return;
                  }
                  pending = json("image", true);
                  selected = item;
                  timer.postDelayed(timeout, 30000);
                  if (!link.image(target, item.data)) home("图片未发送");
                  else refresh();
                });
          });
    }
    if (request == 2 && result == RESULT_OK && data != null)
      connect(data.getStringExtra("invite"), false);
  }

  private void manual() {
    EditText payload = new EditText(this);
    payload.setHint("粘贴二维码中的 JSON");
    payload.setSaveEnabled(false);
    payload.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
    payload.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
    new AlertDialog.Builder(this)
        .setTitle("配对信息")
        .setView(payload)
        .setNegativeButton("取消", null)
        .setPositiveButton("连接", (d, i) -> connect(payload.getText().toString(), false))
        .show();
  }

  private void connect(String payload, boolean resume) {
    if (link != null) return;
    try {
      link = new Link(payload, resume, this);
    } catch (Exception ex) {
      notice("无效的配对信息，请重新扫码");
      return;
    }
    root.removeAllViews();
    LinearLayout body = box(true, BG, 24);
    body.addView(label(link.host, 18, MUTED));
    status = label("正在连接…", 24, TEXT);
    status.setPadding(0, dp(16), 0, dp(24));
    body.addView(status);
    body.addView(button("取消连接", false, () -> home("")));
    root.addView(body, -1, -1);
  }

  public void ended(Link source, String reason) {
    if (link == source) home(reason);
  }

  public void received(Link source, JSONObject data) {
    if (source != link) return;
    if (data.has("code")) status.setText("核对码  " + data.optString("code") + "\n请在电脑上允许连接");
    if (data.has("credential")) {
      try {
        vault.save(
            link.pin,
            json(
                    "v",
                    1,
                    "host",
                    link.host,
                    "port",
                    link.port,
                    "pin",
                    link.pin,
                    "credential",
                    data.optString("credential"))
                .toString());
      } catch (Exception ex) {
        notice("未能保存配对，请在电脑端重新配对");
      }
    }
    if (data.has("accepted")) acknowledge(data);
    if (!data.has("screen") || link == null) return;
    if (frame == null) terminal();
    frame = data;
    String id = data.optString("target");
    String key = data.optString("session", id);
    boolean changed = !session.equals(key) || !target.equals(id);
    String next = Screen.program(data, changed ? "shell" : program);
    if (changed || !program.equals(next)) {
      if (pending != null) {
        home("终端已变化");
        return;
      }
      saveDraft();
      live.resetInput();
      draft.clearFocus();
      selected = null;
      target = id;
      session = key;
      program = next;
      draftKey = link.pin + "." + session + "." + program;
      chat = prefs.getBoolean(draftKey, Screen.chat(program));
      draft.setText(drafts.getOrDefault(draftKey, ""));
      draft.setSelection(draft.length());
    }
    if (selecting.equals(id)) {
      selecting = "";
      timer.removeCallbacks(timeout);
    }
    boolean allowed =
        data.optBoolean("control")
            && !data.optBoolean("inputBusy")
            && !data.optBoolean("waiting")
            && !id.isEmpty()
            && selecting.isEmpty();
    if (!allowed && pending != null && !submitting) queue.clear();
    if (writable && !allowed) live.resetInput();
    writable = allowed;
    String name = "终端";
    int waiting = 0, unread = 0;
    JSONArray panes = data.optJSONArray("panes");
    for (int i = 0; panes != null && i < panes.length(); i++) {
      JSONObject pane = panes.optJSONObject(i);
      if (pane == null) continue;
      if (id.equals(pane.optString("id"))) name = pane.optString("name");
      else if ("waiting".equals(pane.optString("state"))) waiting++;
      else if ("1".equals(pane.optString("unread"))) unread++;
    }
    title.setText(name + "  ▾");
    badge.setText(waiting > 0 ? "● " + waiting : unread > 0 ? "● " + unread : "");
    badge.setTextColor(waiting > 0 ? 0xffffd648 : GREEN);
    status.setText(
        link.host + "  ·  " + (writable ? "可输入" : data.optBoolean("inputBusy") ? "输入被占用" : "只读"));
    status.setTextColor(writable ? GREEN : MUTED);
    boolean follow = changed || !scroll.canScrollVertically(1);
    output.setText(Screen.render(data));
    if (follow) scroll.post(() -> scroll.scrollTo(0, output.getBottom()));
    refresh();
  }

  private void terminal() {
    root.removeAllViews();
    LinearLayout top = box(false, PANEL, 10), info = box(true, PANEL, 4);
    title = label("", 18, TEXT);
    title.setTypeface(Typeface.DEFAULT_BOLD);
    title.setSingleLine();
    title.setEllipsize(TextUtils.TruncateAt.MIDDLE);
    status = label("", 13, MUTED);
    info.addView(title);
    info.addView(status);
    info.setOnClickListener(v -> panes());
    top.addView(info, flex(false));
    badge = label("", 14, GREEN);
    badge.setOnClickListener(v -> panes());
    top.addView(badge);
    top.addView(button("切换", false, this::panes));
    top.addView(button("断开", false, () -> home("")));
    root.addView(top);
    scroll = new ScrollView(this);
    output = label("", prefs.getInt("size", 13), TEXT);
    output.setTypeface(Typeface.MONOSPACE);
    output.setLineSpacing(dp(3), 1);
    output.setPadding(dp(12), dp(12), dp(12), dp(14));
    output.setBreakStrategy(Layout.BREAK_STRATEGY_SIMPLE);
    output.setOnClickListener(v -> focusInput());
    scroll.addView(output);
    root.addView(scroll, flex(true));
    scroll.addOnLayoutChangeListener(
        (v, l, t, r, b, ol, ot, or, ob) -> {
          if (b < ob && output.getHeight() <= scroll.getScrollY() + ob - ot + dp(12))
            scroll.post(() -> scroll.scrollTo(0, output.getBottom()));
        });
    controls = box(true, PANEL, 6);
    root.addView(controls);
    LinearLayout input = box(false, PANEL, 2);
    mode =
        button(
            "",
            false,
            () -> {
              if (pending != null || preparing) return;
              live.resetInput();
              draft.clearFocus();
              chat = !chat;
              prefs.edit().putBoolean(draftKey, chat).apply();
              refresh();
              focusInput();
            });
    mode.setContentDescription("切换输入模式");
    input.addView(mode);
    draft = new EditText(this);
    draft.setInputType(
        InputType.TYPE_CLASS_TEXT
            | InputType.TYPE_TEXT_FLAG_MULTI_LINE
            | InputType.TYPE_TEXT_FLAG_AUTO_CORRECT);
    draft.setMaxLines(4);
    draft.setSaveEnabled(false);
    draft.setImeOptions(android.view.inputmethod.EditorInfo.IME_FLAG_NO_EXTRACT_UI);
    draft.setHint("写消息");
    live = new LiveInput(this, this::enqueue);
    for (EditText e : new EditText[] {draft, live}) {
      e.setTextSize(16);
      e.setMinHeight(dp(44));
      e.setTextColor(TEXT);
      e.setHintTextColor(MUTED);
      e.setPadding(dp(10), dp(6), dp(10), dp(6));
      round(e, BG);
      input.addView(e, flex(false));
    }
    paste = button("只输入", false, () -> submit(false));
    input.addView(paste);
    send = button("发送", true, () -> submit(true));
    input.addView(send);
    controls.addView(input);
    HorizontalScrollView strip = new HorizontalScrollView(this);
    strip.setHorizontalScrollBarEnabled(false);
    shortcuts = box(false, PANEL, 0);
    photo = button("＋", false, this::tools);
    shortcuts.addView(photo);
    photo.setContentDescription("更多输入方式");
    ownership = button("", false, this::ownership);
    controls.addView(ownership);
    String[] names = {"Esc", "Tab", "←", "↑", "↓", "→", "⌫", "↵", "Ctrl+C"};
    String[] keys = {
      "escape", "tab", "left", "up", "down", "right", "backspace", "return", "interrupt"
    };
    for (int i = 0; i < names.length; i++) {
      String key = keys[i];
      shortcuts.addView(
          button(
              names[i],
              false,
              () -> {
                if (key.equals("interrupt")) {
                  String origin = draftKey;
                  confirm(
                      "向当前终端发送 Ctrl+C？",
                      () -> {
                        if (draftKey.equals(origin)) enqueue("key", key);
                      });
                } else enqueue("key", key);
              }));
    }
    strip.addView(shortcuts);
    controls.addView(strip);
    // Landscape IMEs can leave less than 200dp for the entire app.
    top.getViewTreeObserver()
        .addOnGlobalLayoutListener(
            new ViewTreeObserver.OnGlobalLayoutListener() {
              boolean compact;

              public void onGlobalLayout() {
                if (top.getParent() != root) {
                  root.getViewTreeObserver().removeOnGlobalLayoutListener(this);
                  return;
                }
                int height = root.getHeight() - root.getPaddingTop() - root.getPaddingBottom();
                boolean tight = height < dp(300) && root.getWidth() > dp(510);
                if (tight == compact) return;
                compact = tight;
                top.setVisibility(tight ? View.GONE : View.VISIBLE);
                controls.setOrientation(tight ? LinearLayout.HORIZONTAL : LinearLayout.VERTICAL);
                input.setLayoutParams(
                    tight
                        ? new LinearLayout.LayoutParams(0, -2, 1.6f)
                        : new LinearLayout.LayoutParams(-1, -2));
                strip.setLayoutParams(tight ? flex(false) : new LinearLayout.LayoutParams(-1, -2));
                draft.setMaxLines(tight ? 2 : 4);
              }
            });
  }

  @Override
  public boolean dispatchKeyEvent(KeyEvent event) {
    // With a physical keyboard the first character can arrive before a tap.
    // Never auto-route Enter, shortcuts or navigation into a remote session.
    if (frame != null
        && writable
        && visible
        && !submitting
        && !preparing
        && hasWindowFocus()
        && selecting.isEmpty()
        && event.getAction() == KeyEvent.ACTION_DOWN
        && event.getRepeatCount() == 0
        && event.getDeviceId() != KeyCharacterMap.VIRTUAL_KEYBOARD
        && event.isPrintingKey()
        && event.getUnicodeChar() > 32
        && !event.isCtrlPressed()
        && !event.isMetaPressed()
        && !event.isAltPressed()) {
      EditText editor = chat ? draft : live;
      if (!editor.hasFocus()
          && editor.isShown()
          && editor.isEnabled()
          && !(getCurrentFocus() instanceof EditText)) {
        editor.requestFocus();
      }
    }
    return super.dispatchKeyEvent(event);
  }

  private void focusInput() {
    if (!writable || submitting) return;
    EditText view = chat ? draft : live;
    view.requestFocus();
    getSystemService(InputMethodManager.class).showSoftInput(view, 0);
  }

  private void refresh() {
    boolean busy =
        frame.optBoolean("inputBusy") && frame.optBoolean("control") && selecting.isEmpty();
    controls.setVisibility(writable || busy ? View.VISIBLE : View.GONE);
    controls.getChildAt(0).setVisibility(writable ? View.VISIBLE : View.GONE);
    mode.setText(chat ? "对话" : "实时");
    draft.setVisibility(chat ? View.VISIBLE : View.GONE);
    live.setVisibility(chat ? View.GONE : View.VISIBLE);
    boolean locked = preparing || (pending != null && pending.has("image"));
    draft.setEnabled(!submitting && writable);
    live.setEnabled(writable && !locked);
    paste.setEnabled(!locked && !submitting);
    send.setEnabled(!locked && !submitting);
    send.setAlpha(locked ? .45f : 1f);
    send.setVisibility(chat ? View.VISIBLE : View.GONE);
    paste.setVisibility(chat ? View.VISIBLE : View.GONE);
    send.setText(submitting ? "发送中" : "发送");
    photo.setText(locked ? "…" : selected != null ? "图" : "＋");
    photo.setVisibility(busy ? View.GONE : View.VISIBLE);
    ownership.setText("核对后接管输入");
    ownership.setVisibility(
        busy && !frame.optString("inputRevision").isEmpty() ? View.VISIBLE : View.GONE);
    for (int i = 1; i < shortcuts.getChildCount(); i++)
      shortcuts.getChildAt(i).setVisibility(writable ? View.VISIBLE : View.GONE);
  }

  private void panes() {
    if (pending != null || preparing || !selecting.isEmpty()) {
      notice("请等待当前操作完成");
      return;
    }
    JSONArray panes = frame.optJSONArray("panes");
    if (panes == null || panes.length() == 0) {
      notice("暂无共享终端");
      return;
    }
    ArrayList<String> rows = new ArrayList<>(), ids = new ArrayList<>();
    for (int i = 0; i < panes.length(); i++) {
      JSONObject item = panes.optJSONObject(i);
      if (item == null) continue;
      String id = item.optString("id"), project = item.optString("project");
      ids.add(id);
      String state =
          id.equals(target)
              ? "✓  "
              : "waiting".equals(item.optString("state"))
                  ? "🟡 待操作  "
                  : "1".equals(item.optString("unread")) ? "🟢 新输出  " : "";
      rows.add(state + item.optString("name") + (project.isEmpty() ? "" : "\n" + project));
    }
    Link origin = link;
    new AlertDialog.Builder(this)
        .setTitle("共享终端")
        .setItems(
            rows.toArray(new String[0]),
            (d, i) -> {
              if (origin != link || target.equals(ids.get(i)) || pending != null) return;
              live.resetInput();
              selecting = ids.get(i);
              writable = false;
              refresh();
              status.setText("正在切换…");
              timer.postDelayed(timeout, 10000);
              if (!link.send(json("select", selecting))) home("无法切换");
            })
        .show();
  }

  private void tools() {
    if (pending != null || preparing || !writable) return;
    ArrayList<String> rows = new ArrayList<>();
    if (selected != null) rows.add("查看已粘贴的图片");
    if (frame.optBoolean("images")) rows.add("从相册粘贴到当前终端");
    if ("mine".equals(frame.optString("inputState"))) rows.add("释放输入权");
    rows.add("Ctrl+C");
    rows.add("增大字号");
    rows.add("减小字号");
    final Link origin = link;
    final String key = draftKey;
    new AlertDialog.Builder(this)
        .setTitle(title.getText())
        .setItems(
            rows.toArray(new String[0]),
            (d, i) -> {
              if (link != origin || !key.equals(draftKey) || !writable || pending != null) return;
              switch (rows.get(i)) {
                case "从相册粘贴到当前终端":
                  pickerLink = link;
                  pickerKey = key;
                  startActivityForResult(
                      new Intent(Intent.ACTION_OPEN_DOCUMENT)
                          .addCategory(Intent.CATEGORY_OPENABLE)
                          .setType("image/*"),
                      3);
                  break;
                case "查看已粘贴的图片":
                  if (selected == null) return;
                  ImageView view = new ImageView(this);
                  view.setImageBitmap(selected.preview);
                  view.setAdjustViewBounds(true);
                  new AlertDialog.Builder(this).setView(view).setPositiveButton("关闭", null).show();
                  break;
                case "释放输入权":
                  if ("mine".equals(frame.optString("inputState"))) ownership();
                  break;
                case "Ctrl+C":
                  confirm(
                      "向当前终端发送 Ctrl+C？",
                      () -> {
                        if (link == origin && key.equals(draftKey)) enqueue("key", "interrupt");
                      });
                  break;
                default:
                  int size =
                      Math.max(
                          10,
                          Math.min(
                              24,
                              prefs.getInt("size", 13) + (rows.get(i).equals("增大字号") ? 1 : -1)));
                  prefs.edit().putInt("size", size).apply();
                  output.setTextSize(size);
              }
            })
        .show();
  }

  private void ownership() {
    String revision = frame.optString("inputRevision"), origin = draftKey;
    boolean take = frame.optBoolean("inputBusy");
    Runnable action =
        () -> {
          if (!origin.equals(draftKey)
              || pending != null
              || !selecting.isEmpty()
              || frame == null
              || !revision.equals(frame.optString("inputRevision"))) return;
          transmit(json("inputAction", take ? "take" : "release", "revision", revision));
        };
    if (take) confirm("核对电脑端未完成的内容后，接管当前输入？", action);
    else action.run();
  }

  private final Runnable timeout = () -> home("操作超时，请重新连接");

  private void transmit(JSONObject data) {
    try {
      data.put("target", target);
    } catch (JSONException e) {
      throw new IllegalStateException(e);
    }
    pending = data;
    timer.postDelayed(timeout, 15000);
    if (!link.send(data)) home("连接中断");
  }

  private void enqueue(String type, String value) {
    if (preparing || (pending != null && pending.has("image"))) return;
    if (!writable || submitting || link == null || (chat && type.equals("text"))) return;
    if (type.equals("text")
        && (value.contains("\n") || value.contains("\r") || value.length() > 1024)) {
      notice("请切换到对话模式粘贴长文本或多行文字");
      return;
    }
    JSONObject data = json(type, value);
    if (pending == null) transmit(data);
    else if (queue.size() < 128) queue.add(data);
    else home("输入过快，请检查终端");
  }

  private void submit(boolean enter) {
    if (preparing || !writable || pending != null || !chat || draft.length() == 0) return;
    String text = draft.getText().toString();
    if (text.getBytes(java.nio.charset.StandardCharsets.UTF_8).length > 32768) {
      notice("消息超过 32 KB，请分段输入");
      return;
    }
    execute = enter;
    submitting = true;
    refresh();
    boolean paste = text.length() > 1024 || text.contains("\n") || text.contains("\r");
    transmit(json(paste ? "paste" : "text", text));
  }

  private void acknowledge(JSONObject reply) {
    if (pending == null) return;
    timer.removeCallbacks(timeout);
    JSONObject sent = pending;
    pending = null;
    if (sent.has("image")) {
      if (!reply.optBoolean("accepted")) selected = null;
      else notice("图片已粘贴，点「图」查看预览");
      refresh();
    }
    if (sent.optString("key").equals("return") && reply.optBoolean("accepted")) {
      selected = null;
      refresh();
    }
    if (!reply.optBoolean("accepted")) {
      queue.clear();
      submitting = false;
      notice(reply.optString("reason", "输入被拒绝，请核对终端"));
      refresh();
      return;
    }
    if (submitting) {
      if (!sent.has("key")) {
        draft.setText("");
        saveDraft();
        String ticket = reply.optString("inputTicket");
        if (execute && writable && !ticket.isEmpty()) {
          transmit(json("key", "return", "afterText", ticket));
          return;
        }
        if (execute) notice("文字已输入，请核对后手动回车");
      }
      submitting = false;
      refresh();
    }
    if (writable && !queue.isEmpty()) transmit(queue.remove());
    else queue.clear();
  }
}
