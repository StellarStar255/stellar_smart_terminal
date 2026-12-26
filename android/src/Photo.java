package dev.stellar.smartterminal.phone;

import android.content.ContentResolver;
import android.graphics.*;
import android.media.ExifInterface;
import android.net.Uri;
import java.io.*;

final class Photo {
  final byte[] data;
  final Bitmap preview;

  Photo(ContentResolver content, Uri uri) throws IOException {
    if (!"content".equals(uri.getScheme())) throw new IOException();
    BitmapFactory.Options options = new BitmapFactory.Options();
    options.inJustDecodeBounds = true;
    try (InputStream in = content.openInputStream(uri)) {
      BitmapFactory.decodeStream(in, null, options);
    }
    int side = Math.max(options.outWidth, options.outHeight);
    if (side <= 0 || side > 65536) throw new IOException();
    int orientationTag = 1;
    try (InputStream in = content.openInputStream(uri)) {
      if (in != null)
        orientationTag = new ExifInterface(in).getAttributeInt(ExifInterface.TAG_ORIENTATION, 1);
    } catch (IOException ignored) {
    }
    options.inJustDecodeBounds = false;
    options.inSampleSize = 1;
    while (side / options.inSampleSize > 2304) options.inSampleSize *= 2;
    Bitmap source;
    try (InputStream in = content.openInputStream(uri)) {
      source = BitmapFactory.decodeStream(in, null, options);
    }
    if (source == null) throw new IOException();
    Matrix orientation = new Matrix();
    switch (orientationTag) {
      case 2:
        orientation.setScale(-1, 1);
        break;
      case 3:
        orientation.setRotate(180);
        break;
      case 4:
        orientation.setScale(1, -1);
        break;
      case 5:
        orientation.setRotate(90);
        orientation.postScale(-1, 1);
        break;
      case 6:
        orientation.setRotate(90);
        break;
      case 7:
        orientation.setRotate(-90);
        orientation.postScale(-1, 1);
        break;
      case 8:
        orientation.setRotate(-90);
        break;
    }
    preview =
        Bitmap.createBitmap(source, 0, 0, source.getWidth(), source.getHeight(), orientation, true);
    ByteArrayOutputStream encoded = new ByteArrayOutputStream();
    for (int quality : new int[] {92, 80, 65}) {
      encoded.reset();
      if (!preview.compress(Bitmap.CompressFormat.JPEG, quality, encoded)) throw new IOException();
      if (encoded.size() <= 4 * 1024 * 1024) break;
    }
    if (encoded.size() > 4 * 1024 * 1024) throw new IOException();
    data = encoded.toByteArray();
  }
}
