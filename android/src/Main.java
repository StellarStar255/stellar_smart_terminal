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
  private TerminalScroll scroll;
  private EditText draft;
  private LiveInput live;
  private TextView photo, more;
  private Dialog panePicker, imagePreview;
  private Link pickerLink;
  private String pickerKey, pickerTarget;
  private Photo selected;
  private boolean preparing;
  private boolean savedLink;
  private TextView switcher, reading, latest;
  private LinearLayout sidebar;
  private PaneOrder paneOrder;
  private PaneList paneList;
  private String paneSignature = "";
  private boolean wide;
  private ReaderDialog reader;
  private final java.util.concurrent.ExecutorService worker =
      java.util.concurrent.Executors.newSingleThreadExecutor();
  private JSONObject frame, pending;
  private Runnable afterClaim;
  private boolean needsClaim, claimingImage;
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

  private TextView rotationButton(boolean compact) {
    TextView button = button("", false, null);
    Rotation.bind(this, button, compact);
    return button;
  }

  private TextView button(String text, boolean primary, Runnable action) {
    TextView v = label(text, 15, primary ? BG : TEXT);
    round(v, primary ? GOLD : CARD);
    v.setTypeface(Typeface.DEFAULT_BOLD);
    v.setGravity(Gravity.CENTER);
    v.setForeground(
        new android.graphics.drawable.RippleDrawable(
            android.content.res.ColorStateList.valueOf(primary ? 0x40000000 : 0x40ffffff),
            null,
            v.getBackground().getConstantState().newDrawable()));
    v.setMinWidth(dp(48));
    v.setMinHeight(dp(48));
    v.setPadding(dp(10), dp(6), dp(10), dp(6));
    if (action != null) v.setOnClickListener(view -> action.run());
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
    Rotation.apply(this);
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
    if (panePicker != null) panePicker.dismiss();
    if (imagePreview != null) imagePreview.dismiss();
    if (reader != null) {
      reader.dismiss();
      reader = null;
    }
    saveDraft();
    if (live != null) {
      live.resetInput();
      live = null;
    }
    if (link != null) link.close();
    timer.removeCallbacks(timeout);
    if (pending != null) message = "发送结果未知，请检查电脑后再试";
    link = null;
    if (scroll != null) scroll.bind(null, false);
    frame = pending = null;
    afterClaim = null;
    needsClaim = claimingImage = false;
    draft = null;
    queue.clear();
    writable = submitting = false;
    session = target = program = selecting = draftKey = "";
    selected = null;
    pickerLink = null;
    preparing = false;
    root.removeAllViews();
    ScrollView page = new ScrollView(this);
    page.setFillViewport(true);
    root.addView(page, -1, -1);
    LinearLayout center = box(true, BG, 0);
    center.setGravity(Gravity.CENTER);
    page.addView(center);
    LinearLayout body = box(true, BG, 20);
    center.addView(body);
    LinearLayout brand = box(false, BG, 0);
    ImageView icon = new ImageView(this);
    icon.setImageDrawable(getApplicationInfo().loadIcon(getPackageManager()));
    icon.setClipToOutline(true);
    round(icon, CARD);
    brand.addView(icon, dp(50), dp(50));
    TextView heading = label("Stellar Terminal", 26, TEXT);
    heading.setTypeface(Typeface.DEFAULT_BOLD);
    heading.setPadding(dp(14), 0, 0, 0);
    heading.setMaxLines(1);
    heading.setAutoSizeTextTypeUniformWithConfiguration(
        14, 26, 1, android.util.TypedValue.COMPLEX_UNIT_SP);
    brand.addView(heading, flex(false));
    TextView direction = rotationButton(true);
    brand.addView(direction);
    body.addView(brand);
    if (!message.isEmpty()) {
      TextView warning = label(message, 15, GOLD);
      warning.setPadding(0, dp(16), 0, 0);
      body.addView(warning);
    }

    LinearLayout columns = box(true, BG, 0);
    columns.setGravity(Gravity.TOP);
    columns.setPadding(0, dp(24), 0, 0);
    body.addView(columns);
    LinearLayout saved = card("已配对的电脑");
    LinearLayout pair = card("连接新电脑");
    View gap = new View(this);
    String[] pins = vault.pins();
    if (pins.length > 0) {
      columns.addView(saved);
      columns.addView(gap, dp(16), dp(16));
    }
    columns.addView(pair);
    page.addOnLayoutChangeListener(
        (v, l, t, r, b, ol, ot, or, ob) -> {
          int width = r - l;
          boolean wide = width >= dp(700) && pins.length > 0;
          int limit = Math.min(width, dp(wide ? 940 : 492));
          if (body.getLayoutParams().width == limit) return;
          Rotation.bind(this, direction, limit < dp(470));
          body.setLayoutParams(new LinearLayout.LayoutParams(limit, -2));
          columns.setOrientation(wide ? LinearLayout.HORIZONTAL : LinearLayout.VERTICAL);
          for (View panel : new View[] {saved, pair})
            panel.setLayoutParams(wide ? flex(false) : new LinearLayout.LayoutParams(-1, -2));
        });
    TextView help = label("在电脑端打开「手机共享」，生成一次性二维码。已在共享时，选择「配对另一部手机」。", 15, MUTED);
    help.setLineSpacing(dp(4), 1);
    help.setPadding(0, 0, 0, dp(18));
    pair.addView(help);
    TextView scan = button("扫描二维码", true, this::scan);
    scan.setMinHeight(dp(52));
    pair.addView(scan, -1, -2);
    pair.addView(new View(this), -1, dp(8));
    pair.addView(button("粘贴配对信息", false, this::manual), -1, -2);
    for (String pin : pins) {
      LinearLayout row = box(false, CARD, 6);
      round(row, CARD);
      LinearLayout details = box(true, Color.TRANSPARENT, 6);
      String name = "配对已失效", address = "请重新扫码";
      try {
        JSONObject item = new JSONObject(vault.read(pin));
        String host = item.getString("host");
        name = item.optString("computer", host);
        address = (name.equals(host) ? "端口 " : host + "  ·  ") + item.getInt("port");
      } catch (Exception ignored) {
      }
      TextView device = label(name, 17, TEXT);
      device.setTypeface(Typeface.DEFAULT_BOLD);
      device.setSingleLine();
      device.setEllipsize(TextUtils.TruncateAt.MIDDLE);
      details.addView(device);
      details.addView(label(address, 13, MUTED));
      Runnable reconnect =
          () -> {
            try {
              connect(vault.read(pin), true);
            } catch (Exception e) {
              notice("请重新扫码");
            }
          };
      details.setOnClickListener(v -> reconnect.run());
      row.addView(details, flex(false));
      TextView open = button("连接", false, reconnect);
      open.setTextColor(GREEN);
      row.addView(open);
      String display = name;
      TextView more =
          button(
              "⋮",
              false,
              () ->
                  confirm(
                      "从本机移除「" + display + "」的配对记录？",
                      () -> {
                        vault.remove(pin);
                        prefs.edit().remove("paneOrder." + pin).apply();
                        home("");
                      }));
      more.setTextSize(22);
      more.setContentDescription("移除配对 " + display);
      row.addView(more);
      saved.addView(row);
      saved.addView(new View(this), -1, dp(8));
    }
  }

  private LinearLayout card(String heading) {
    LinearLayout panel = box(true, PANEL, 20);
    round(panel, PANEL);
    TextView caption = label(heading, 19, TEXT);
    caption.setTypeface(Typeface.DEFAULT_BOLD);
    caption.setPadding(0, 0, 0, dp(16));
    panel.addView(caption);
    return panel;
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
    if (request == 3) {
      final Link original = pickerLink;
      final String key = pickerKey;
      final String pane = pickerTarget;
      pickerLink = null;
      if (result != RESULT_OK || data == null || data.getData() == null) return;
      if (!canAttach(original, key, pane)) {
        notice("终端状态已变化，未发送图片");
        return;
      }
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
                  refresh();
                  if (!canAttach(original, key, pane)) notice("终端状态已变化，未发送图片");
                  else if (item == null) notice("无法读取图片，请换一张重试");
                  else previewPhoto(item, original, key, pane);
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
      savedLink = resume;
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
    if (data.has("history")) {
      if (scroll != null && scroll.receive(data)) return;
      if (reader != null) reader.receive(data);
      return;
    }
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
        savedLink = true;
      } catch (Exception ex) {
        notice("未能保存配对，请在电脑端重新配对");
      }
    }
    if (data.has("accepted")) acknowledge(data);
    if (!data.has("screen") || link == null) return;
    if (frame == null) {
      String computer = data.optString("computer").trim();
      if (savedLink && !computer.isEmpty()) {
        try {
          JSONObject item = new JSONObject(vault.read(link.pin));
          if (!computer.equals(item.optString("computer")))
            vault.save(link.pin, item.put("computer", computer).toString());
        } catch (Exception ignored) {
          /* The original pairing still works. */
        }
      }
      terminal();
    }
    JSONObject previous = frame;
    frame = data;
    String id = data.optString("target");
    String key = data.optString("session", id);
    boolean changed = !session.equals(key) || !target.equals(id);
    if (reader != null && (changed || !reader.compatible(data))) {
      reader.dismiss();
      reader = null;
    }
    String next = Screen.program(data, changed ? "shell" : program);
    if (changed || !program.equals(next)) {
      if (imagePreview != null) imagePreview.dismiss();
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
    needsClaim =
        data.optBoolean("inputBusy")
            && "take".equals(data.optString("inputAction"))
            && !data.optString("inputRevision").isEmpty();
    boolean allowed =
        data.optBoolean("control")
            && (!data.optBoolean("inputBusy") || needsClaim)
            && !data.optBoolean("waiting")
            && !id.isEmpty()
            && selecting.isEmpty();
    if (afterClaim != null
        && (!allowed
            || !needsClaim
            || !pending.optString("revision").equals(data.optString("inputRevision")))) {
      afterClaim = null;
      queue.clear();
    }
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
    title.setText(name);
    updateSidebar(panes);
    reading.setText(Screen.history(data) ? "历史" : "阅读");
    badge.setText(waiting > 0 ? "● " + waiting : unread > 0 ? "● " + unread : "");
    badge.setTextColor(waiting > 0 ? 0xffffd648 : GREEN);
    status.setText(
        (!selecting.isEmpty()
                ? "正在切换…"
                : writable ? "可输入" : data.optBoolean("inputBusy") ? "输入被占用" : "只读")
            + "  ·  "
            + link.host);
    status.setTextColor(writable ? GREEN : MUTED);
    if (changed
        || !Screen.sameOutput(previous, data)
        || !previous.optString("altScreen").equals(data.optString("altScreen"))
        || !previous.optString("inputProgram").equals(data.optString("inputProgram"))) {
      boolean follow = changed || !scroll.canScrollVertically(1);
      Spannable text = Screen.render(data);
      BottomHint.mark(text, program, this::backToBottom);
      output.setText(text);
      if (follow) scroll.followNextLayout(changed);
    }
    refresh();
  }

  private void backToBottom() {
    if (!writable || link == null || !selecting.isEmpty()) {
      notice("当前终端不可输入，无法返回底部");
      return;
    }
    if (preparing || submitting || pending != null) {
      notice("请等待当前操作完成");
      return;
    }
    // Never queue Escape behind another command or send it on a local scroll.
    scroll.scrollTo(0, output.getBottom());
    enqueue("key", "escape");
  }

  private void updateSidebar(JSONArray panes) {
    if (!wide) return;
    String signature = target + ":" + panes;
    if (signature.equals(paneSignature)) return;
    if (paneList.defer(
        () -> {
          if (frame != null) updateSidebar(frame.optJSONArray("panes"));
        })) return;
    paneSignature = signature;
    List<JSONObject> ordered = paneOrder.sorted(panes);
    boolean rebuild = sidebar.getChildCount() != ordered.size() + 1;
    for (int i = 0; !rebuild && i < ordered.size(); i++) {
      rebuild = !PaneOrder.identity(ordered.get(i)).equals(sidebar.getChildAt(i + 1).getTag());
    }
    if (rebuild) {
      sidebar.removeAllViews();
      boolean sortable = ordered.size() > 1;
      TextView heading = label(sortable ? "共享终端  ·  长按排序" : "共享终端", sortable ? 14 : 16, MUTED);
      heading.setPadding(dp(10), dp(10), 0, dp(16));
      sidebar.addView(heading);
    }
    for (int i = 0; i < ordered.size(); i++) {
      JSONObject pane = ordered.get(i);
      String id = pane.optString("id");
      boolean current = id.equals(target);
      boolean waiting = "waiting".equals(pane.optString("state"));
      boolean unread = "1".equals(pane.optString("unread"));
      if (rebuild) {
        LinearLayout row = box(true, Color.TRANSPARENT, 12);
        TextView name = label("", 16, TEXT);
        name.setMaxLines(2);
        name.setEllipsize(TextUtils.TruncateAt.END);
        name.setTypeface(Typeface.DEFAULT_BOLD);
        row.addView(name);
        TextView detail = label("", 13, MUTED);
        detail.setSingleLine();
        detail.setEllipsize(TextUtils.TruncateAt.END);
        detail.setPadding(0, dp(4), 0, 0);
        row.addView(detail);
        row.setFocusable(true);
        paneList.addPane(row, PaneOrder.identity(pane));
      }
      LinearLayout row = (LinearLayout) sidebar.getChildAt(i + 1);
      TextView name = (TextView) row.getChildAt(0), detail = (TextView) row.getChildAt(1);
      if (rebuild || row.isSelected() != current) {
        round(row, current ? 0xff392c22 : Color.TRANSPARENT);
        row.setSelected(current);
        name.setTextColor(current ? GOLD : TEXT);
      }
      if (!pane.optString("name").contentEquals(name.getText()))
        name.setText(pane.optString("name"));
      String project = pane.optString("project");
      String activity = pane.optString("state");
      String state =
          waiting
              ? "待操作"
              : current
                  ? "当前"
                  : unread
                      ? "新输出"
                      : "idle".equals(activity) ? "空闲" : "output".equals(activity) ? "有输出" : "运行中";
      String description = state + (project.isEmpty() ? "" : "  ·  " + project);
      if (!description.contentEquals(detail.getText())) detail.setText(description);
      detail.setTextColor(waiting ? 0xffffd648 : unread && !current ? GREEN : MUTED);
      row.setOnClickListener(v -> selectPane(id));
    }
  }

  private void selectPane(String id) {
    if (target.equals(id) || id.isEmpty() || link == null || frame == null) return;
    // A pane can close while a touch is held or the picker is open.
    if (paneOrder.sorted(frame.optJSONArray("panes")).stream()
        .noneMatch(pane -> id.equals(pane.optString("id")))) {
      notice("该终端已不再共享");
      return;
    }
    if (pending != null || preparing || !selecting.isEmpty()) {
      notice("请等待当前操作完成");
      return;
    }
    live.resetInput();
    selecting = id;
    writable = false;
    refresh();
    status.setText("正在切换…");
    timer.postDelayed(timeout, 10000);
    if (!link.send(json("select", selecting))) home("无法切换");
  }

  private int fontSize() {
    return prefs.getInt(
        "size", getResources().getConfiguration().smallestScreenWidthDp >= 600 ? 16 : 13);
  }

  private void resizeText(int delta) {
    int size = Math.max(10, Math.min(24, fontSize() + delta));
    prefs.edit().putInt("size", size).apply();
    boolean follow = !scroll.canScrollVertically(1);
    output.setTextSize(size);
    if (follow) scroll.followNextLayout(false);
  }

  private void readOutput() {
    if (frame == null || reader != null || !selecting.isEmpty()) return;
    reader = new ReaderDialog(this, link, frame, fontSize(), this::resizeText);
    reader.setOnDismissListener(
        d -> {
          if (reader == d) reader = null;
        });
    reader.show();
  }

  private void terminal() {
    wide = false;
    paneSignature = "";
    root.removeAllViews();
    LinearLayout top = box(false, PANEL, 6), info = box(true, PANEL, 4);
    title = label("", 18, TEXT);
    title.setTypeface(Typeface.DEFAULT_BOLD);
    title.setSingleLine();
    title.setEllipsize(TextUtils.TruncateAt.MIDDLE);
    status = label("", 13, MUTED);
    status.setSingleLine();
    status.setEllipsize(TextUtils.TruncateAt.END);
    info.addView(title);
    info.addView(status);
    info.setOnClickListener(v -> panes());
    top.addView(info, flex(false));
    badge = label("", 14, GREEN);
    badge.setOnClickListener(v -> panes());
    top.addView(badge);
    switcher = button("切换", false, this::panes);
    top.addView(switcher);
    reading = button("阅读", false, this::readOutput);
    top.addView(reading);
    top.addView(rotationButton(true));
    top.addView(
        button(
            "断开",
            false,
            () -> {
              if (pending != null || preparing) notice("请等待当前操作完成");
              else home("");
            }));
    LinearLayout workspace = box(false, BG, 0);
    root.addView(workspace, flex(true));
    paneOrder = new PaneOrder(prefs, link.pin);
    sidebar = box(true, PANEL, 10);
    PaneList list =
        new PaneList(
            sidebar,
            order -> {
              paneOrder.save(order);
              paneSignature = "";
              updateSidebar(frame.optJSONArray("panes"));
            });
    paneList = list;
    list.setBackgroundColor(PANEL);
    list.setVisibility(View.GONE);
    workspace.addView(list, dp(238), -1);
    LinearLayout content = box(true, BG, 0);
    workspace.addView(content, new LinearLayout.LayoutParams(0, -1, 1));
    content.addView(top);
    FrameLayout viewport = new FrameLayout(this);
    content.addView(viewport, flex(true));
    scroll =
        new TerminalScroll(
            this,
            data ->
                link != null
                    && writable
                    && pending == null
                    && !preparing
                    && !submitting
                    && link.send(data),
            () -> notice("电脑未确认滚动，请重试"));
    output = label("", fontSize(), TEXT);
    output.setOnTouchListener(new BottomHint());
    output.setTypeface(Typeface.MONOSPACE);
    output.setLineSpacing(dp(3), 1);
    output.setPadding(dp(12), dp(12), dp(12), dp(14));
    output.setBreakStrategy(Layout.BREAK_STRATEGY_SIMPLE);
    scroll.addView(output);
    viewport.addView(scroll);
    latest = button("↓ 最新输出", false, () -> scroll.scrollTo(0, output.getBottom()));
    latest.setVisibility(View.GONE);
    FrameLayout.LayoutParams place =
        new FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM | Gravity.END);
    place.setMargins(0, 0, dp(12), dp(12));
    viewport.addView(latest, place);
    scroll.setOnScrollChangeListener(
        (v, x, y, ox, oy) ->
            latest.setVisibility(scroll.canScrollVertically(1) ? View.VISIBLE : View.GONE));
    scroll.addOnLayoutChangeListener(
        (v, l, t, r, b, ol, ot, or, ob) -> {
          if (b < ob && output.getHeight() <= scroll.getScrollY() + ob - ot + dp(12))
            scroll.scrollTo(0, output.getBottom());
        });
    controls = box(true, PANEL, 6);
    content.addView(controls);
    LinearLayout input = box(false, PANEL, 2);
    mode =
        button(
            "",
            false,
            () -> {
              if (!writable || pending != null || preparing) return;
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
    draft.setHorizontallyScrolling(false);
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
    photo = button("图片", false, this::pickPhoto);
    shortcuts.addView(photo);
    photo.setContentDescription("发送图片");
    more = button("更多", false, this::tools);
    more.setContentDescription("更多输入方式");
    shortcuts.addView(more);
    ownership = label("其他设备正在输入，请稍候", 14, MUTED);
    ownership.setPadding(dp(10), dp(12), dp(10), dp(12));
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
                if (!writable) return;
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
                if (workspace.getParent() != root) {
                  root.getViewTreeObserver().removeOnGlobalLayoutListener(this);
                  return;
                }
                int height = root.getHeight() - root.getPaddingTop() - root.getPaddingBottom();
                int width = root.getWidth() - root.getPaddingLeft() - root.getPaddingRight();
                boolean tight = height < dp(300) && width > dp(510);
                boolean showList = width >= dp(700) && (!tight || width >= dp(840));
                int rail = width >= dp(900) ? dp(238) : dp(184);
                if (showList && list.getLayoutParams().width != rail) {
                  list.setLayoutParams(new LinearLayout.LayoutParams(rail, -1));
                }
                if (wide != showList) {
                  wide = showList;
                  if (!wide) list.finish(false);
                  list.setVisibility(wide ? View.VISIBLE : View.GONE);
                  switcher.setVisibility(wide ? View.GONE : View.VISIBLE);
                  if (frame != null) updateSidebar(frame.optJSONArray("panes"));
                }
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
    scroll.bind(frame, writable && !needsClaim && !preparing && !submitting);
    // A selection temporarily revokes input, not the current pane's layout.
    // Keep its footer in place until the destination's permissions arrive.
    if (!selecting.isEmpty()) {
      draft.setEnabled(false);
      live.setEnabled(false);
      return;
    }
    boolean busy = !writable && frame.optBoolean("inputBusy") && frame.optBoolean("control");
    controls.setVisibility(writable || busy ? View.VISIBLE : View.GONE);
    controls.getChildAt(0).setVisibility(writable ? View.VISIBLE : View.GONE);
    mode.setText(chat ? "对话 ▾" : "实时 ▾");
    draft.setVisibility(chat ? View.VISIBLE : View.GONE);
    live.setVisibility(chat ? View.GONE : View.VISIBLE);
    boolean locked = preparing || claimingImage || (pending != null && pending.has("image"));
    draft.setEnabled(!submitting && writable && !locked);
    live.setEnabled(writable && !locked);
    paste.setEnabled(!locked && !submitting);
    send.setEnabled(!locked && !submitting);
    send.setAlpha(locked ? .45f : 1f);
    send.setVisibility(chat ? View.VISIBLE : View.GONE);
    paste.setVisibility(chat ? View.VISIBLE : View.GONE);
    send.setText(submitting ? "发送中" : "发送");
    photo.setText(preparing ? "读取中" : locked ? "发送中" : "图片");
    photo.setVisibility(writable && frame.optBoolean("images") ? View.VISIBLE : View.GONE);
    photo.setEnabled(!locked && !submitting && pending == null);
    ownership.setVisibility(busy ? View.VISIBLE : View.GONE);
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
    Link origin = link;
    panePicker =
        new PanePicker(
            this,
            paneOrder.sorted(panes),
            target,
            id -> {
              if (origin == link) selectPane(id);
            });
    panePicker.setOnDismissListener(
        d -> {
          if (panePicker == d) panePicker = null;
        });
    panePicker.show();
  }

  private boolean canAttach(Link original, String key, String pane) {
    return original != null
        && link == original
        && draftKey.equals(key)
        && target.equals(pane)
        && writable
        && !preparing
        && !submitting
        && pending == null
        && frame != null
        && frame.optBoolean("images");
  }

  private void pickPhoto() {
    if (!canAttach(link, draftKey, target)) return;
    pickerLink = link;
    pickerKey = draftKey;
    pickerTarget = target;
    try {
      startActivityForResult(
          new Intent(Intent.ACTION_OPEN_DOCUMENT)
              .addCategory(Intent.CATEGORY_OPENABLE)
              .setType("image/*"),
          3);
    } catch (ActivityNotFoundException e) {
      pickerLink = null;
      notice("未找到系统图片选择器");
    }
  }

  private void previewPhoto(Photo item, Link original, String key, String pane) {
    ImageView view = new ImageView(this);
    view.setImageBitmap(item.preview);
    view.setAdjustViewBounds(true);
    view.setMaxHeight(getResources().getDisplayMetrics().heightPixels / 3);
    view.setScaleType(ImageView.ScaleType.FIT_CENTER);
    view.setContentDescription("图片预览");
    LinearLayout body = box(true, PANEL, 16);
    TextView heading = label(title.getText().toString(), 17, TEXT);
    heading.setMaxLines(2);
    heading.setEllipsize(TextUtils.TruncateAt.MIDDLE);
    body.addView(heading);
    view.setPadding(0, dp(12), 0, dp(12));
    body.addView(view, -1, -2);
    boolean withDraft = chat && draft.length() > 0;
    String hint = chat ? (withDraft ? "发送时将附上当前草稿并回车" : "发送会提交当前输入行") : "粘贴到当前终端，不回车";
    body.addView(label(hint, 14, MUTED));
    ScrollView page = new ScrollView(this);
    page.addView(body);
    Dialog dialog = new Dialog(this);
    dialog.requestWindowFeature(Window.FEATURE_NO_TITLE);
    LinearLayout actions = box(false, PANEL, 0);
    actions.setPadding(0, dp(12), 0, 0);
    actions.addView(button("取消", false, dialog::dismiss));
    if (chat)
      actions.addView(
          button(
              "只粘贴",
              false,
              () -> {
                dialog.dismiss();
                sendPhoto(item, original, key, pane, false);
              }));
    boolean enter = chat;
    actions.addView(
        button(
            enter ? "发送并回车" : "粘贴图片",
            true,
            () -> {
              dialog.dismiss();
              sendPhoto(item, original, key, pane, enter);
            }),
        flex(false));
    body.addView(actions);
    round(body, PANEL);
    dialog.setContentView(page);
    dialog.getWindow().setBackgroundDrawableResource(android.R.color.transparent);
    dialog.setCanceledOnTouchOutside(true);
    imagePreview = dialog;
    dialog.show();
    dialog
        .getWindow()
        .setLayout(dp(Math.min(480, getResources().getConfiguration().screenWidthDp - 24)), -2);
    imagePreview.setOnDismissListener(
        d -> {
          if (imagePreview == d) imagePreview = null;
        });
  }

  private void sendPhoto(Photo item, Link original, String key, String pane, boolean enter) {
    if (!canAttach(original, key, pane)) {
      notice("终端状态已变化，未发送图片");
      return;
    }
    if (enter
        && draft.getText().toString().getBytes(java.nio.charset.StandardCharsets.UTF_8).length
            > 32768) {
      notice("消息超过 32 KB，请分段输入");
      return;
    }
    if (needsClaim) {
      claimingImage = true;
      claimInput(() -> sendPhoto(item, original, key, pane, enter));
      return;
    }
    scroll.cancelGesture();
    pending = json("image", true, "enter", enter);
    selected = item;
    timer.postDelayed(timeout, 30000);
    if (!link.image(pane, item.data)) home("图片未发送");
    else refresh();
  }

  private void tools() {
    if (pending != null || preparing || !writable) return;
    ArrayList<String> rows = new ArrayList<>();
    if (selected != null) rows.add("查看已粘贴的图片");
    if (frame.optBoolean("images")) rows.add("发送图片");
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
                case "发送图片":
                  pickPhoto();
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
                  resizeText(rows.get(i).equals("增大字号") ? 1 : -1);
              }
            })
        .show();
  }

  private void ownership() {
    if (!selecting.isEmpty()
        || pending != null
        || preparing
        || frame == null
        || !frame.optBoolean("control")) return;
    String revision = frame.optString("inputRevision");
    if (revision.isEmpty() || !"release".equals(frame.optString("inputAction"))) return;
    transmit(json("inputAction", "release", "revision", revision));
    if (frame != null) refresh();
  }

  private final Runnable timeout = () -> home("操作超时，请重新连接");

  // Only a real input request can claim a released line. Keep the first
  // operation separate from the ordinary queue until the desktop confirms.
  private void claimInput(Runnable resume) {
    afterClaim = resume;
    transmit(json("inputAction", "take", "revision", frame.optString("inputRevision")));
    if (frame != null) refresh();
  }

  private void transmit(JSONObject data) {
    if (needsClaim && !data.has("inputAction")) {
      claimInput(() -> transmit(data));
      return;
    }
    try {
      data.put("target", target);
    } catch (JSONException e) {
      throw new IllegalStateException(e);
    }
    scroll.cancelGesture();
    pending = data;
    timer.postDelayed(timeout, 15000);
    if (!link.send(data)) home("连接中断");
  }

  private void enqueue(String type, String value) {
    if (preparing || claimingImage || (pending != null && pending.has("image"))) return;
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
    if ("take".equals(sent.optString("inputAction"))) {
      Runnable resume = afterClaim;
      afterClaim = null;
      claimingImage = false;
      if (reply.optBoolean("accepted")
          && resume != null
          && writable
          && visible
          && target.equals(sent.optString("target"))
          && needsClaim
          && sent.optString("revision").equals(frame.optString("inputRevision"))) {
        needsClaim = false;
        resume.run();
      } else {
        queue.clear();
        submitting = false;
        notice("输入状态已变化，未发送，请核对终端");
      }
      if (frame != null) refresh();
      return;
    }
    if (sent.has("inputAction")) refresh();
    if (sent.has("image")) {
      if (!reply.optBoolean("accepted")) selected = null;
      refresh();
      if (reply.optBoolean("accepted")) {
        if (sent.optBoolean("enter") && writable && chat && visible && frame.optBoolean("images")) {
          if (draft.length() > 0) submit(true);
          else transmit(json("key", "return"));
        } else notice("图片已粘贴，未回车");
        return;
      }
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
