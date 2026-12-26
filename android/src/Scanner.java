package dev.stellar.smartterminal.phone;

import android.app.Activity;
import android.content.Intent;
import android.hardware.Camera;
import android.os.Bundle;
import android.view.*;
import android.widget.*;
import com.google.zxing.*;
import com.google.zxing.common.HybridBinarizer;
import com.google.zxing.qrcode.QRCodeReader;
import java.util.concurrent.*;

@SuppressWarnings("deprecation")
public final class Scanner extends Activity implements SurfaceHolder.Callback {
  private Camera camera;
  private SurfaceView surface;
  private final ExecutorService worker = Executors.newSingleThreadExecutor();

  public void onCreate(Bundle state) {
    super.onCreate(state);
    getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
    FrameLayout root = new FrameLayout(this);
    surface = new SurfaceView(this);
    root.addView(surface);
    TextView note = new TextView(this);
    note.setText("对准电脑端的一次性二维码");
    note.setTextSize(18);
    note.setTextColor(0xffffffff);
    note.setGravity(Gravity.CENTER);
    note.setBackgroundColor(0xb0101217);
    note.setPadding(0, 42, 0, 110);
    root.addView(note, new FrameLayout.LayoutParams(-1, -2, Gravity.BOTTOM));
    setContentView(root);
    surface.getHolder().addCallback(this);
  }

  public void surfaceCreated(SurfaceHolder holder) {
    open();
  }

  public void surfaceChanged(SurfaceHolder h, int format, int w, int height) {}

  public void surfaceDestroyed(SurfaceHolder holder) {
    release();
  }

  protected void onResume() {
    super.onResume();
    if (surface.getHolder().getSurface().isValid()) open();
  }

  protected void onPause() {
    release();
    super.onPause();
  }

  protected void onDestroy() {
    worker.shutdownNow();
    super.onDestroy();
  }

  private void release() {
    if (camera != null) {
      camera.setOneShotPreviewCallback(null);
      camera.release();
      camera = null;
    }
  }

  private void open() {
    if (camera != null || isFinishing()) return;
    try {
      camera = Camera.open();
      Camera.Parameters settings = camera.getParameters();
      if (settings.getSupportedFocusModes().contains("continuous-picture"))
        settings.setFocusMode("continuous-picture");
      Camera.Size best = null;
      for (Camera.Size size : settings.getSupportedPreviewSizes())
        if (size.width <= 1440 && (best == null || best.width < size.width)) best = size;
      if (best != null) settings.setPreviewSize(best.width, best.height);
      camera.setParameters(settings);
      camera.setDisplayOrientation(90);
      camera.setPreviewDisplay(surface.getHolder());
      camera.startPreview();
      Camera.Size size = camera.getParameters().getPreviewSize();
      surface.setLayoutParams(
          new FrameLayout.LayoutParams(
              -1,
              Math.round(surface.getWidth() * (float) size.width / size.height),
              Gravity.CENTER));
      camera.setOneShotPreviewCallback(this::scan);
    } catch (Exception ex) {
      Toast.makeText(this, "摄像头不可用，请粘贴配对信息", Toast.LENGTH_LONG).show();
      finish();
    }
  }

  private void scan(byte[] bytes, Camera source) {
    if (source != camera || bytes == null) return;
    Camera.Size s = source.getParameters().getPreviewSize();
    worker.execute(
        () -> {
          try {
            LuminanceSource y =
                new PlanarYUVLuminanceSource(
                    bytes, s.width, s.height, 0, 0, s.width, s.height, false);
            String value =
                new QRCodeReader().decode(new BinaryBitmap(new HybridBinarizer(y))).getText();
            runOnUiThread(
                () -> {
                  if (camera != source) return;
                  setResult(RESULT_OK, new Intent().putExtra("invite", value));
                  finish();
                });
          } catch (ReaderException | RuntimeException ignored) {
            runOnUiThread(
                () -> {
                  if (source == camera) source.setOneShotPreviewCallback(this::scan);
                });
          }
        });
  }
}
