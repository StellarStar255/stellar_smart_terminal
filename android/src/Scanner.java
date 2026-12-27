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
    Rotation.apply(this);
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
    int padding = Math.round(getResources().getDisplayMetrics().density * 20);
    root.setFitsSystemWindows(true);
    note.setPadding(padding, padding, padding, padding);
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
      Camera.CameraInfo info = new Camera.CameraInfo();
      int id = 0;
      for (; id < Camera.getNumberOfCameras(); id++) {
        Camera.getCameraInfo(id, info);
        if (info.facing == Camera.CameraInfo.CAMERA_FACING_BACK) break;
      }
      if (id == Camera.getNumberOfCameras()) {
        id = 0;
        Camera.getCameraInfo(id, info);
      }
      camera = Camera.open(id);
      Camera.Parameters settings = camera.getParameters();
      if (settings.getSupportedFocusModes().contains("continuous-picture"))
        settings.setFocusMode("continuous-picture");
      Camera.Size best = null;
      for (Camera.Size size : settings.getSupportedPreviewSizes())
        if (size.width <= 1440 && (best == null || best.width < size.width)) best = size;
      if (best != null) settings.setPreviewSize(best.width, best.height);
      camera.setParameters(settings);
      int rotation = getWindowManager().getDefaultDisplay().getRotation() * 90;
      int angle =
          info.facing == Camera.CameraInfo.CAMERA_FACING_FRONT
              ? (720 - info.orientation - rotation) % 360
              : (info.orientation - rotation + 360) % 360;
      camera.setDisplayOrientation(angle);
      camera.setPreviewDisplay(surface.getHolder());
      camera.startPreview();
      Camera.Size size = camera.getParameters().getPreviewSize();
      int width = angle % 180 == 0 ? size.width : size.height;
      int height = angle % 180 == 0 ? size.height : size.width;
      View container = (View) surface.getParent();
      float scale =
          Math.min((float) container.getWidth() / width, (float) container.getHeight() / height);
      surface.setLayoutParams(
          new FrameLayout.LayoutParams(
              Math.round(scale * width), Math.round(scale * height), Gravity.CENTER));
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
