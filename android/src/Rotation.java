package dev.stellar.smartterminal.phone;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.content.pm.ActivityInfo;
import android.content.res.Configuration;
import android.widget.TextView;

final class Rotation {
  private static final String KEY = "screen_direction";
  private static final String[] OPTIONS = {"跟随系统", "锁定横屏", "锁定竖屏"};

  private static int choice(Activity activity) {
    return activity.getSharedPreferences("modes", Context.MODE_PRIVATE).getInt(KEY, 0);
  }

  static int request(int choice, int orientation) {
    if (choice == 1)
      return orientation == Configuration.ORIENTATION_LANDSCAPE
          ? ActivityInfo.SCREEN_ORIENTATION_LOCKED
          : ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE;
    if (choice == 2)
      return orientation == Configuration.ORIENTATION_PORTRAIT
          ? ActivityInfo.SCREEN_ORIENTATION_LOCKED
          : ActivityInfo.SCREEN_ORIENTATION_PORTRAIT;
    return ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED;
  }

  static void apply(Activity activity) {
    int direction =
        request(choice(activity), activity.getResources().getConfiguration().orientation);
    if (activity.getRequestedOrientation() != direction)
      activity.setRequestedOrientation(direction);
  }

  static void bind(Activity activity, TextView button, boolean compact) {
    int selected = choice(activity);
    String label = "屏幕旋转 · " + OPTIONS[selected];
    button.setText(compact ? (selected == 0 ? "旋转" : "已锁") : label);
    button.setContentDescription(label);
    button.setTooltipText(label);
    button.setTextColor(selected == 0 ? 0xfff4f5fa : 0xffffad54);
    button.setOnClickListener(
        v ->
            new AlertDialog.Builder(activity)
                .setTitle("屏幕旋转")
                .setSingleChoiceItems(
                    OPTIONS,
                    selected,
                    (dialog, index) -> {
                      dialog.dismiss();
                      activity
                          .getSharedPreferences("modes", Context.MODE_PRIVATE)
                          .edit()
                          .putInt(KEY, index)
                          .apply();
                      bind(activity, button, compact);
                      apply(activity);
                    })
                .setNegativeButton("取消", null)
                .show());
  }
}
