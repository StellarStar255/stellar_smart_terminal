# Stellar Terminal for Android

Android 8.0+ 原生试用版，使用 Smart Terminal 现有的手机共享服务。当前界面为简体中文。

## 连接电脑

1. 在电脑端打开手机共享，选择手机能直连的局域网或 Tailscale 地址，生成一次性二维码。
2. 在手机点「扫描二维码」。核对两端显示的六位数字后，在电脑端允许查看。只有电脑允许输入时才显示输入栏。
3. 如果电脑端选择记住设备，手机使用 Android Keystore 中的密钥加密保存配对凭据。下次点首页的电脑地址即可重连。如果地址发生变化，请检查电脑的共享设置。
4. 点顶部标题或「切换」选择终端。黄点表示其他终端待操作，绿点表示有未读输出。

每个电脑端共享服务当前只能记住一台手机。已有 iPhone 配对时，建议用单独的测试环境体验，避免撤销原有配对。手机上的「移除」只删除本地记录，撤销权限需在电脑端操作。请勿分享二维码、配对信息或核对码。

## 输入和图片

- 点「对话」或「实时」切换，选择按电脑、会话和程序类别保存。AI 对话默认先编辑草稿。程序信息不可用时会参考当前输入行，使用前请留意模式。
- 「发送」先输入文字，收到电脑确认后再发送带凭据的回车。「只输入」不回车。断线后请先核对电脑，避免重复执行。草稿只在当前应用进程内保留。请勿在对话模式中输入密码。
- 实时模式下键盘直接操作远端终端。底部快捷键可左右滑动。点「＋」调整字号、释放输入权或选图。选择图片后会直接粘贴到当前终端，仍需手动回车。点「图」查看最近一次粘贴的图片。
- 进入后台约 30 秒后断开连接。首版支持直连、单图预览和当前屏幕，不含中继自动选路、后台通知、多图浏览和远端历史翻页。

## 本地构建

在项目根目录使用 JDK 17、Android SDK Platform 35、Build Tools 35.0.1 和 Platform Tools。设置 ANDROID_HOME，确保 java、javac、jar、keytool、zip、curl、shasum 在 PATH 中。

```sh
bash android/build.sh
adb install -r android/build/Stellar-Terminal-Android.apk
```

脚本从 Maven Central 下载 [OkHttp](https://github.com/square/okhttp)、[Okio](https://github.com/square/okio) 和 [ZXing](https://github.com/zxing/zxing)，核对固定 SHA-256。使用本地测试密钥签名，不用于商店发布。

## 模拟器验证

选择专用测试模拟器，设置 ANDROID_SERIAL。测试 APK 的包名与应用分开。

```sh
bash android/build.sh --test
adb install -r android/build/Checks.apk
adb shell am instrument -w dev.stellar.smartterminal.phone.checks/dev.stellar.smartterminal.phone.Checks
```

输入法检查使用真实的 Android InputConnection，检查拼音组合、提交、删除、回车、过期事件及前台程序识别。成功时输出 `checks=PASS`。

端到端测试在安装了桌面端依赖的 Python 环境内运行。用新建临时目录启动独立的 Qt 服务，仅监听回环地址，输入写入测试记录，不会送到真实 Shell。

```sh
D=$(mktemp -d)
python3 scripts/check_android_peer.py "$D" &
while [ ! -f "$D/port" ]; do sleep 1; done
port=$(cat "$D/port")
echo "$D"
```

启动 Android 15 模拟器时加上 `-camera-back "imagefile:$D/camera.png"`，再执行 `adb reverse tcp:$port tcp:$port`。打开应用并扫码，看到核对码后依次执行 `touch "$D/approve"` 和 `touch "$D/control"`，分别检查只读和允许输入。检查 `$D/events` 的窗格编号及十六进制字节。图片测试只核对目标、权限和 JPEG 边界，成功后生成 `$D/image-ok`。执行 `touch "$D/stop"` 和 `adb reverse --remove tcp:$port` 结束测试。测试目录含临时凭据，请勿提交。
