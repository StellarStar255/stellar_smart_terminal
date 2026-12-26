package dev.stellar.smartterminal.phone;

import android.os.Handler;
import android.os.Looper;
import java.net.*;
import java.security.*;
import java.security.cert.*;
import java.util.concurrent.TimeUnit;
import javax.net.ssl.*;
import okhttp3.*;
import org.json.*;

final class Link extends WebSocketListener {
  interface Events {
    void received(Link source, JSONObject frame);

    void ended(Link source, String reason);
  }

  private final Handler handler = new Handler(Looper.getMainLooper());
  private final Events events;
  private final WebSocket socket;
  final String host, pin;
  final int port;
  private final String login;
  private boolean closed;
  private long lastResponse;

  static JSONObject json(Object... values) {
    JSONObject result = new JSONObject();
    try {
      for (int i = 0; i < values.length; i += 2) result.put((String) values[i], values[i + 1]);
    } catch (JSONException e) {
      throw new IllegalArgumentException(e);
    }
    return result;
  }

  static boolean local(String host) throws Exception {
    if (!host.matches("[0-9a-fA-F:.]+")) return false;
    if (!host.contains(":") && !host.matches("[0-9]{1,3}(\\.[0-9]{1,3}){3}")) return false;
    InetAddress ip = InetAddress.getByName(host);
    byte[] bytes = ip.getAddress();
    if (bytes.length == 16) return ip.isLoopbackAddress() || (bytes[0] & 255) == 253;
    return host.equals(ip.getHostAddress())
        && (ip.isSiteLocalAddress()
            || host.equals("127.0.0.1")
            || (bytes[0] == 100 && (bytes[1] & 192) == 64));
  }

  Link(String payload, boolean resume, Events events) throws Exception {
    JSONObject invite = new JSONObject(payload);
    this.events = events;
    host = invite.getString("host");
    port = invite.getInt("port");
    pin = invite.getString("pin");
    String secret = invite.getString(resume ? "credential" : "secret");
    if (invite.getInt("v") != 1
        || port < 1
        || port > 65535
        || !local(host)
        || !pin.matches("[0-9a-f]{64}")
        || !secret.matches("[A-Za-z0-9_-]{43}")) throw new IllegalArgumentException();
    login =
        json(resume ? "resume" : "secret", secret, "v", 2, "colors", "1", "frameAck", "1")
            .toString();
    X509TrustManager trust =
        new X509TrustManager() {
          public void checkClientTrusted(X509Certificate[] chain, String auth)
              throws CertificateException {
            throw new CertificateException();
          }

          public void checkServerTrusted(X509Certificate[] chain, String auth)
              throws CertificateException {
            if (chain == null || chain.length == 0 || !matches(chain[0]))
              throw new CertificateException();
          }

          public X509Certificate[] getAcceptedIssuers() {
            return new X509Certificate[0];
          }
        };
    SSLContext tls = SSLContext.getInstance("TLS");
    tls.init(null, new TrustManager[] {trust}, null);
    OkHttpClient client =
        new OkHttpClient.Builder()
            .sslSocketFactory(tls.getSocketFactory(), trust)
            .hostnameVerifier(
                (name, session) -> {
                  try {
                    return matches(session.getPeerCertificates()[0]);
                  } catch (SSLException e) {
                    return false;
                  }
                })
            .proxy(Proxy.NO_PROXY)
            .followRedirects(false)
            .followSslRedirects(false)
            .retryOnConnectionFailure(false)
            .connectTimeout(8, TimeUnit.SECONDS)
            .build();
    HttpUrl url = new HttpUrl.Builder().scheme("https").host(host).port(port).build();
    socket = client.newWebSocket(new Request.Builder().url(url).build(), this);
  }

  private boolean matches(java.security.cert.Certificate cert) {
    try {
      byte[] actual = MessageDigest.getInstance("SHA-256").digest(cert.getEncoded());
      byte[] expected = new byte[32];
      for (int i = 0; i < expected.length; i++)
        expected[i] = (byte) Integer.parseInt(pin.substring(2 * i, 2 * i + 2), 16);
      return MessageDigest.isEqual(actual, expected);
    } catch (GeneralSecurityException ex) {
      return false;
    }
  }

  public void onOpen(WebSocket ws, Response response) {
    handler.post(
        () -> {
          if (closed) return;
          lastResponse = android.os.SystemClock.elapsedRealtime();
          ws.send(login);
          handler.postDelayed(this::ping, 8000);
        });
  }

  private void ping() {
    if (closed) return;
    if (android.os.SystemClock.elapsedRealtime() - lastResponse > 25000) {
      fail("连接超时");
      return;
    }
    send(json("ping", true));
    handler.postDelayed(this::ping, 8000);
  }

  public void onMessage(WebSocket ws, String text) {
    if (text.length() > 4194304) {
      fail("终端画面过大");
      return;
    }
    try {
      JSONObject frame = new JSONObject(text);
      handler.post(
          () -> {
            if (closed) return;
            lastResponse = android.os.SystemClock.elapsedRealtime();
            events.received(this, frame);
            if (frame.has("frameID")) send(json("seenFrame", frame.optString("frameID")));
          });
    } catch (JSONException ex) {
      fail("无法读取终端数据");
    }
  }

  public void onFailure(WebSocket ws, Throwable t, Response response) {
    fail(t instanceof SSLException ? "证书不匹配，请重新扫码" : "连接失败，请检查网络和电脑端共享");
  }

  public void onClosing(WebSocket ws, int code, String reason) {
    fail("电脑已断开连接");
  }

  private void fail(String reason) {
    handler.post(
        () -> {
          if (!closed) {
            close();
            events.ended(this, reason);
          }
        });
  }

  boolean send(JSONObject data) {
    return !closed && socket.send(data.toString());
  }

  boolean image(String target, byte[] jpeg) {
    if (closed || !target.matches("[0-9a-f]{24}")) return false;
    return socket.send(new okio.Buffer().writeUtf8(target).write(jpeg).readByteString());
  }

  void close() {
    closed = true;
    handler.removeCallbacksAndMessages(null);
    socket.cancel();
  }
}
