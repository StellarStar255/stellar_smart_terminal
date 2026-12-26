package dev.stellar.smartterminal.phone;

import android.content.*;
import android.security.keystore.*;
import android.util.Base64;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.Arrays;
import javax.crypto.*;
import javax.crypto.spec.GCMParameterSpec;

final class Vault {
  private static final String ALIAS = "stellar.terminal.pairing";
  private final SharedPreferences prefs;

  Vault(Context context) {
    prefs = context.getSharedPreferences("devices", Context.MODE_PRIVATE);
  }

  private SecretKey key() throws Exception {
    KeyStore store = KeyStore.getInstance("AndroidKeyStore");
    store.load(null);
    if (store.containsAlias(ALIAS)) return (SecretKey) store.getKey(ALIAS, null);
    KeyGenerator gen = KeyGenerator.getInstance("AES", "AndroidKeyStore");
    gen.init(
        new KeyGenParameterSpec.Builder(
                ALIAS, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .build());
    return gen.generateKey();
  }

  void save(String pin, String value) throws Exception {
    Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
    cipher.init(Cipher.ENCRYPT_MODE, key());
    cipher.updateAAD(pin.getBytes(StandardCharsets.UTF_8));
    byte[] body = cipher.doFinal(value.getBytes(StandardCharsets.UTF_8));
    byte[] bytes = Arrays.copyOf(cipher.getIV(), 12 + body.length);
    System.arraycopy(body, 0, bytes, 12, body.length);
    prefs.edit().putString(pin, Base64.encodeToString(bytes, Base64.NO_WRAP)).apply();
  }

  String read(String pin) throws Exception {
    byte[] bytes = Base64.decode(prefs.getString(pin, ""), Base64.NO_WRAP);
    Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
    cipher.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, bytes, 0, 12));
    cipher.updateAAD(pin.getBytes(StandardCharsets.UTF_8));
    return new String(cipher.doFinal(bytes, 12, bytes.length - 12), StandardCharsets.UTF_8);
  }

  String[] pins() {
    return prefs.getAll().keySet().toArray(new String[0]);
  }

  void remove(String pin) {
    prefs.edit().remove(pin).apply();
  }
}
