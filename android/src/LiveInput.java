package dev.stellar.smartterminal.phone;

import android.content.Context;
import android.text.InputType;
import android.view.KeyEvent;
import android.view.inputmethod.*;
import android.widget.EditText;

// Keep IME composition local. Only commitText/finishComposingText reaches the shell.
final class LiveInput extends EditText {
  interface Sink {
    void emit(String type, String value);
  }

  private final Sink sink;
  private int generation;

  void resetInput() {
    generation++;
    clearFocus();
    getText().clear();
  }

  LiveInput(Context context, Sink sink) {
    super(context);
    this.sink = sink;
    setInputType(
        InputType.TYPE_CLASS_TEXT
            | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
            | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
    setImeOptions(
        EditorInfo.IME_FLAG_NO_EXTRACT_UI
            | EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING
            | EditorInfo.IME_ACTION_SEND);
    setSaveEnabled(false);
    setHint("实时输入 · 回车执行");
    setOnEditorActionListener(
        (v, action, event) -> {
          if (event == null || event.getAction() == KeyEvent.ACTION_DOWN) enter();
          return true;
        });
  }

  private void flush() {
    String value = getText().toString();
    getText().clear();
    if (!value.isEmpty()) sink.emit("text", value);
  }

  private void enter() {
    flush();
    sink.emit("key", "return");
  }

  public InputConnection onCreateInputConnection(EditorInfo info) {
    InputConnection base = super.onCreateInputConnection(info);
    if (base == null) return null;
    final int token = generation;
    return new InputConnectionWrapper(base, false) {
      private boolean active() {
        return token == generation && hasFocus() && isEnabled();
      }

      public boolean commitText(CharSequence text, int pos, TextAttribute attributes) {
        return commitText(text, pos);
      }

      public boolean setComposingText(CharSequence text, int pos, TextAttribute attributes) {
        return setComposingText(text, pos);
      }

      public boolean setComposingText(CharSequence text, int pos) {
        return active() && super.setComposingText(text, pos);
      }

      public boolean performEditorAction(int action) {
        return active() && super.performEditorAction(action);
      }

      public boolean sendKeyEvent(KeyEvent key) {
        return active() && super.sendKeyEvent(key);
      }

      public boolean deleteSurroundingTextInCodePoints(int before, int after) {
        if (getText().length() == 0) return deleteSurroundingText(before, after);
        return active() && super.deleteSurroundingTextInCodePoints(before, after);
      }

      public boolean commitText(CharSequence value, int pos) {
        if (!active()) return false;
        getText().clear();
        if ("\n".contentEquals(value)) enter();
        else if (value.length() > 0) sink.emit("text", value.toString());
        return true;
      }

      public boolean finishComposingText() {
        if (!active()) return false;
        flush();
        return super.finishComposingText();
      }

      public boolean deleteSurroundingText(int before, int after) {
        if (!active()) return false;
        if (getText().length() == 0 && before == 1 && after == 0 && hasFocus()) {
          sink.emit("key", "backspace");
          return true;
        }
        return super.deleteSurroundingText(before, after);
      }
    };
  }

  // Android normally moves focus to a toolbar button on Tab or a D-pad key.
  // Let the IME handle candidate navigation while it has local composition.
  @Override
  public boolean onKeyDown(int code, KeyEvent event) {
    if (!isEnabled() || !hasFocus()) return false;
    if (getText().length() == 0) {
      String key = null;
      if (event.hasNoModifiers()) {
        switch (code) {
          case KeyEvent.KEYCODE_TAB:
            key = "tab";
            break;
          case KeyEvent.KEYCODE_ESCAPE:
            key = "escape";
            break;
          case KeyEvent.KEYCODE_DPAD_LEFT:
            key = "left";
            break;
          case KeyEvent.KEYCODE_DPAD_RIGHT:
            key = "right";
            break;
          case KeyEvent.KEYCODE_DPAD_UP:
            key = "up";
            break;
          case KeyEvent.KEYCODE_DPAD_DOWN:
            key = "down";
            break;
        }
      } else if (code == KeyEvent.KEYCODE_TAB && event.hasModifiers(KeyEvent.META_SHIFT_ON)) {
        key = "backtab";
      }
      if (key != null) {
        sink.emit("key", key);
        return true;
      }
    }
    if (code == KeyEvent.KEYCODE_ENTER || code == KeyEvent.KEYCODE_NUMPAD_ENTER) {
      enter();
      return true;
    }
    if (getText().length() == 0) {
      if (code == KeyEvent.KEYCODE_DEL) {
        sink.emit("key", "backspace");
        return true;
      }
      int c = event.getUnicodeChar();
      if (c >= 32 && Character.isValidCodePoint(c)) {
        sink.emit("text", new String(Character.toChars(c)));
        return true;
      }
    }
    return super.onKeyDown(code, event);
  }

  public boolean onTextContextMenuItem(int id) {
    if (id == android.R.id.paste || id == android.R.id.pasteAsPlainText) {
      boolean result = super.onTextContextMenuItem(id);
      flush();
      return result;
    }
    return super.onTextContextMenuItem(id);
  }
}
