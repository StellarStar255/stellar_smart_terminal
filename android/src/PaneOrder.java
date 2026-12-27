package dev.stellar.smartterminal.phone;

import android.content.SharedPreferences;
import java.util.*;
import org.json.*;

final class PaneOrder {
  private final SharedPreferences prefs;
  private final String key;
  private final Map<String, Integer> ranks = new HashMap<>();

  PaneOrder(SharedPreferences prefs, String pin) {
    this.prefs = prefs;
    key = "paneOrder." + pin;
    try {
      JSONArray list = new JSONArray(prefs.getString(key, "[]"));
      for (int i = 0; i < list.length(); i++) ranks.put(list.getString(i), i);
    } catch (JSONException invalid) {
      ranks.clear();
    }
  }

  static String identity(JSONObject pane) {
    String session = pane.optString("session");
    return session.isEmpty() ? pane.optString("id") : session;
  }

  List<JSONObject> sorted(JSONArray panes) {
    List<JSONObject> result = new ArrayList<>();
    for (int i = 0; panes != null && i < panes.length(); i++) {
      JSONObject item = panes.optJSONObject(i);
      if (item != null && !item.optString("id").isEmpty()) result.add(item);
    }
    // Stable sort keeps newly shared panes in desktop order, after the saved ones.
    if (!ranks.isEmpty())
      result.sort(Comparator.comparingInt(p -> ranks.getOrDefault(identity(p), Integer.MAX_VALUE)));
    return result;
  }

  void save(List<String> sessions) {
    ranks.clear();
    for (int i = 0; i < sessions.size(); i++) ranks.put(sessions.get(i), i);
    prefs.edit().putString(key, new JSONArray(sessions).toString()).apply();
  }
}
