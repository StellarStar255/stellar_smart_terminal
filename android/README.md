# Stellar Terminal for Android

Android 8.0+ 原生试用版 0.2.3，使用 Smart Terminal 现有的手机共享服务。当前界面为简体中文。

## 屏幕旋转

点首页或终端右上角的「旋转」或「已锁」（宽屏首页显示「屏幕旋转」），可选择跟随系统、锁定横屏或锁定竖屏。默认跟随系统。选择会保留到下次启动，也适用于扫码和阅读。只影响本应用，分屏或浮窗时方向可能由系统决定。

## 连接电脑

1. 在电脑端打开手机共享，选择手机能直连的局域网或 Tailscale 地址，生成一次性二维码。
2. 在手机点「扫描二维码」。核对两端显示的六位数字后，在电脑端允许查看。只有电脑允许输入时才显示输入栏。
3. 如果电脑端选择记住设备，手机使用 Android Keystore 中的密钥加密保存配对凭据。下次点首页的电脑地址即可重连。成功重连后，首页会显示电脑名称。如果地址发生变化，请检查电脑的共享设置。
4. 平板宽屏可在左侧直接切换终端。窄屏点顶部标题或「切换」。黄点表示其他终端待操作，绿点表示有未读输出。
5. 长按侧栏中的终端，上下拖动后松手即可排序。拖到上下边缘会自动滚动，移出侧栏再松手可取消。排序仅保存在本机，按配对区分，窄屏切换列表也沿用该顺序。重连同一批运行中的会话时顺序不变，新会话排在后面。

已有手机共享时，在电脑端的「管理手机」菜单选择「配对另一部手机…」，在新窗口选地址并生成一次性二维码。新设备的权限单独设置。首页电脑旁的「⋮」可移除本机记录，撤销权限需在电脑端操作。请勿分享二维码、配对信息或核对码。

## 阅读输出

- 点「阅读」打开当前画面的静态副本，长按选取和复制文字。只读模式也可以用 A− / A+ 调整终端字号。返回后继续看实时输出。
- 电脑允许共享回滚历史且终端处于普通屏幕时，入口显示为「历史」。向上滚动查看旧内容，点「加载更早的输出」继续翻页。查看历史不会滚动电脑上的终端。
- 「查找」区分大小写，在已经加载的内容中定位上一个或下一个匹配项。历史仅读入内存，切换会话或撤销历史权限会关闭阅读窗口。

## 输入和图片

- 点击或滚动终端输出区不会弹出软键盘。需要打字时，点底部输入框。
- 点「对话」或「实时」切换，选择按电脑、会话和程序类别保存。AI 对话默认先编辑草稿。程序信息不可用时会参考当前输入行，使用前请留意模式。
- 「发送」先输入文字，收到电脑确认后再发送带凭据的回车。「只输入」不回车。断线后请先核对电脑，避免重复执行。草稿只在当前应用进程内保留。请勿在对话模式中输入密码。
- 实时模式下键盘直接操作远端终端。底部快捷键可左右滑动。点「更多」调整字号、释放输入权或选图。选择图片后会直接粘贴到当前终端，仍需手动回车。点「图片」查看最近一次粘贴的图片。
- 进入后台约 30 秒后断开连接。当前支持直连和单图预览，暂不支持中继自动选路、后台通知和多图浏览。

## 本地构建

在项目根目录使用 JDK 17、Android SDK Platform 35、Build Tools 35.0.1 和 Platform Tools。设置 ANDROID_HOME，确保 java、javac、jar、keytool、zip、curl、shasum 在 PATH 中。

```sh
bash android/build.sh
adb install -r android/build/Stellar-Terminal-Android.apk
```

脚本从 Maven Central 下载 [OkHttp](https://github.com/square/okhttp)、[Okio](https://github.com/square/okio) 和 [ZXing](https://github.com/zxing/zxing)，核对固定 SHA-256。使用本地测试密钥签名，不用于商店发布。覆盖升级时需使用原签名密钥。

## 模拟器验证

选择专用测试模拟器，设置 ANDROID_SERIAL。测试 APK 的包名与应用分开。

```sh
bash android/build.sh --test
adb install -r android/build/Checks.apk
adb shell am instrument -w dev.stellar.smartterminal.phone.checks/dev.stellar.smartterminal.phone.Checks
```

输入法检查使用真实的 Android InputConnection，检查拼音组合、提交、删除、回车、过期事件及前台程序识别。成功时输出 `checks=PASS`。

端到端测试在安装了桌面端依赖的 Python 环境内运行。如需验证历史，在启动前于空测试目录创建名为 `history` 的空文件，服务会生成 260 行样例。移走此文件可验证撤销历史权限。用新建临时目录启动独立的 Qt 服务，仅监听回环地址，输入写入测试记录，不会送到真实 Shell。

```sh
D=$(mktemp -d)
python3 scripts/check_android_peer.py "$D" &
while [ ! -f "$D/port" ]; do sleep 1; done
port=$(cat "$D/port")
echo "$D"
```

启动 Android 15 模拟器时加上 `-camera-back "imagefile:$D/camera.png"`，再执行 `adb reverse tcp:$port tcp:$port`。打开应用并扫码，看到核对码后依次执行 `touch "$D/approve"` 和 `touch "$D/control"`，分别检查只读和允许输入。检查 `$D/events` 的窗格编号及十六进制字节。图片测试只核对目标、权限和 JPEG 边界，成功后生成 `$D/image-ok`。执行 `touch "$D/stop"` 和 `adb reverse --remove tcp:$port` 结束测试。测试目录含临时凭据，请勿提交。
