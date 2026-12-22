# Packaging & Release / 打包与发布

如何把 Stellar Smart Terminal 打包成 macOS 应用(`.app` / `.dmg`)并发布到 GitHub Release。

## 自动发版(推荐)/ Automated release

仓库配置了 GitHub Actions(`.github/workflows/release.yml`):**推送 `v*` tag 即自动发版**——
macOS runner 跑 `build.sh` 产出 DMG + zip,Windows runner 跑 `build.bat` 产出 onedir zip,
并用 **Inno Setup**(`installer.iss`)额外打出 `*-windows-x64-setup.exe` 安装包,
Linux runner(Ubuntu)跑 `build.sh` 把 onedir 打成 `*-linux-amd64.deb`(含 `.desktop`
桌面入口与图标),三个平台都跑离屏测试和原生交互检查。三平台构建和测试全部通过、五个安装包齐全后，
由统一发布任务上传至草稿、再次核对并正式发布，避免用户下载到不完整版本。已存在的草稿只补传产物；已公开版本不覆盖附件。
notes 不会被覆盖；新建的 release 优先使用对应的 `docs/releases/<tag>.md`，缺少该文件时使用 GitHub 自动生成的 notes，之后可用 `gh release edit` 替换。

Ubuntu/Debian 用户:下载 `*-linux-amd64.deb`,`sudo apt install ./Stellar-Smart-Terminal-*.deb`
(自动拉取 `libxcb-cursor0` 等依赖),装好后在应用菜单搜 “Stellar Smart Terminal” 或命令行
跑 `stellar-smart-terminal`。

Windows 用户两种安装方式:

- **安装包(推荐)**:下载 `*-windows-x64-setup.exe`,双击安装。用户级安装(无需管理员、不弹
  UAC),自动建开始菜单 + 桌面快捷方式(向导里可取消勾选),自带卸载程序。
- **免安装 zip**:下载 `*-windows-x64.zip`,解压后运行 `StellarSmartTerminal.exe`。

> Inno Setup(`ISCC.exe`)已预装在 GitHub `windows-latest` runner 上,CI 无需额外安装。
> 本地编译安装包:`"C:\Program Files (x86)\Inno Setup 6\ISCC.exe" /DMyAppVersion=1.8.0 installer.iss`
> (需先 `build.bat` 产出 `dist\StellarSmartTerminal\`)。

所以日常发版只需:

```bash
# 1. 更新版本号(见下文「更新版本号」),提交推送
# 2. 打 tag 并推送,剩下交给 CI
git tag -a v1.7.0 -m "v1.7.0"
git push origin v1.7.0
gh run watch   # 可选:盯着跑完
```

下文的手动流程仍然有效,作为 CI 不可用时的备份,或需要本地验证产物时使用。

### 在本机完成 iPhone 发布检查

当 GitHub 的 Mac 运行器紧张时，先推送版本提交到 main，在本地创建版本标签，**推送标签前**执行下面的命令。使用已安装项目依赖、Xcode 和 XcodeGen 的 Mac，启动竖屏 iPhone 模拟器。多台模拟器同时运行时请设置 SIMULATOR_UDID。登录 gh 的账号需要有提交状态写入权限，且须由同一账号推送标签。

```bash
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
tag=$(git describe --exact-match --tags HEAD)
python scripts/release_phone.py record "$tag" && git push origin "refs/tags/$tag"
```

脚本从版本提交导出源码，依次运行配对、中继恢复及五项菜单测试。全部通过后才向该提交写入带标签和 SHA 的成功状态，不上传本机日志。仅试跑可用 `python scripts/release_phone.py test`，它使用当前工作树且不写 GitHub。

Release 的 phone_source 只采信推送标签的维护者报告的匹配结果。这是维护者声明，GitHub 不会独立重放本机测试。缺少记录、身份不符、查询失败或手动全平台试跑时，phone_ui 使用托管 Mac。三平台测试、安装验证、公证和正式发布检查照常执行。

推送后才补录不会改变已选的运行器。若仅因托管 Mac 不可用导致手机任务未完成，先按上面的 record 命令补测，不重复推送标签。确认原运行已经结束、其余所需检查全部成功、构建产物仍有效且版本尚未公开，再重新运行检查来源的任务及其下游。仅重跑失败任务会复用已成功的 phone_source。

```bash
# run_id 为目标标签的 Release 运行编号
job=$(gh run view "$run_id" --json jobs --jq '.jobs[] | select(.name == "Check for local iPhone verification") | .databaseId')
test -n "$job" && gh run rerun "$run_id" --job "$job"
```

仅适用于包含 phone_source 的版本。不要为消除红叉改写历史标签或覆盖公开附件。

> 注:GitHub 托管的 macOS runner 均为 Apple Silicon,Intel mac 包需自备机器手动构建。

## 并行检查与试跑 / Parallel checks and dry runs

推送版本标签或手动运行 Release 后，构建、原生交互测试、离屏测试可以同时启动。GitHub 实际分配的并发数和 Apple 公证排队时间会影响总耗时。

- 每个平台的离屏测试分为四组。每组都收集完整套件，再按文件分配，保留模块内的执行顺序和共享 fixture。分组权重来自历史耗时，新增文件自动分配。可根据任务日志末尾的慢测试报告调整 `scripts/release_shards.py`。一组失败时，其他组继续运行。
- 原生任务优先验证弹窗、窗口切换及导航手柄。原生交互仍在各自的桌面内串行执行，避免争抢键盘焦点和剪贴板。
- macOS 构建任务生成签名应用，公证任务下载同一次运行的签名归档，校验签名和开发团队，再分别公证并盖章应用与 DMG。Windows 和 Linux 单独构建各自安装包。安装验证从本次运行下载对应产物。pip 缓存只复用依赖下载。
- 工作流产物保留 7 天。正式发布只接受标签推送，要求所有平台的离屏、原生和安装验证成功，并在上传前及发布前分别检查五个安装包。测试任务没有发布写权限。

在默认分支试跑完整流程（会签名和公证，不会创建或更改 GitHub Release）：

```bash
gh workflow run release.yml --ref main
gh run list --workflow release.yml --event workflow_dispatch --limit 3
```

仅验证 Windows 时追加 `-f windows_only=true`。排查 macOS 原生崩溃时可追加 `-f mac_diagnostics=true`，额外串行运行诊断套件。手动运行的中间产物仅供验证，用户请下载正式发布页上的安装包。

本地复现某个离屏分组（例如第 2 组）：

```bash
QT_QPA_PLATFORM=offscreen .venv-build/bin/python -m pytest tests/ -p scripts.release_shards --release-shard 2 --timeout=60 --timeout-method=thread --durations=20
```

## 用 gh 盯发版 / Monitoring releases with gh

发版进度、产物、失败日志都可以用 [GitHub CLI](https://cli.github.com/)(`gh`)在命令行看,
不用开浏览器。

### 安装 gh(Windows)

```powershell
winget install --id GitHub.cli -e
```

> 装完**当前终端的 PATH 不会即时刷新**,新开一个终端 `gh` 才可用;或在当前终端执行
> `$env:Path = [Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [Environment]::GetEnvironmentVariable("Path","User")`
> 立刻刷新。macOS 用 `brew install gh`。

首次使用先登录(交互式):`gh auth login` → 选 `GitHub.com` → `HTTPS` → 浏览器授权。

### 常用命令

```bash
gh run list --workflow=release.yml --limit 3   # 最近几次发版的状态
gh run watch <run-id> --exit-status            # 盯着某次跑完
gh run view <run-id>                           # 看各 job / 各步骤成败
gh run view <run-id> --log-failed              # 只看失败步骤的日志
gh release view v1.8.0 --json assets --jq '.assets[].name'  # 确认产物是否齐全
```

一次成功的发版,`gh release view` 应能看到五个产物:`*-windows-x64-setup.exe`、
`*-windows-x64.zip`、`*-macOS-arm64.dmg`、`*-macOS-arm64.zip`、`*-linux-amd64.deb`。

## CI 失败后重新发版 / Re-running a failed release

`v*` tag 的工作流跑的是 **tag 当时指向的 commit**，在 main 上修改不会改变旧运行。
旧流程可能没有正式版附件保护，因此已公开版本不要直接重跑旧 tag 的上传步骤。

- **偶发失败(flaky),代码无需改**:直接重跑失败的 job
  ```bash
  gh run rerun <run-id> --failed
  ```
  GitHub 会重新运行失败任务和依赖这些结果的后续任务。离屏分组失败时可复用已经成功的构建和公证结果。公证失败时可复用签名应用。若必需的产物已过期，需要重新构建。持续失败时请排查日志并修复原因。

- **凭据失效**：用下文的 `scripts/update_ci_notary.py` 验证并更新公证 secrets。
  然后在最新 main 上手动运行 Release 工作流验证，不上传或覆盖已发布版本。
- **需要改代码才能修**：在 main 上提交修复并验证；需要发布安装包时，递增补丁版本后创建新标签：
  ```bash
  git commit -am "fix: ..." && git push origin main
  # 同步 spec、pyproject 和发布说明版本后提交，再创建下一个版本的标签
  git tag -a v1.8.1 -m "v1.8.1"
  git push origin v1.8.1
  ```
  不强推旧版本标签、不覆盖已公开附件。历史失败运行保留，新运行如实显示修复后的状态。

## 前置要求 / Prerequisites

- macOS(Apple Silicon 机器上打出的是 arm64 包,Intel Mac 无法运行)
- `python3`(3.10+)
- 发布需要 [GitHub CLI](https://cli.github.com/)(`gh`),且已 `gh auth login`

打包脚本用到的 `sips`、`iconutil`、`hdiutil` 都是 macOS 自带工具,无需安装。

## 一键打包 / Build

```bash
./build.sh
```

脚本会自动完成:

1. 创建/复用独立构建虚拟环境 `.venv-build/`(不污染系统环境)
2. 安装 `requirements.txt` 依赖 + PyInstaller
3. 从 `assets/smart_terminal.png` 生成 `.icns` 图标(已存在则跳过)
4. 用 PyInstaller(配置见 `smart_terminal.spec`)构建 onedir 和 `.app` bundle
5. 生成拖拽安装的 DMG(内含 `.app` + `Applications` 软链接)

产物在 `dist/` 下:

| 产物 | 用途 |
|------|------|
| `Stellar Smart Terminal.app` | 应用本体,`open` 可直接运行验证 |
| `Stellar-Smart-Terminal-v<版本>-macOS-arm64.dmg` | 分发给用户(推荐) |
| `StellarSmartTerminal/` | onedir 原始输出,一般不直接分发 |

打包后建议本地跑一次验证:

```bash
open "dist/Stellar Smart Terminal.app"
```

如需从头重新打包,删掉 `build/`、`dist/`(必要时连同 `.venv-build/`)再跑脚本。

### 真实 SSH 回归 / Real SSH regression

端口转发另有真实 OpenSSH 端到端测试，使用临时密钥、独立配置和仅监听本机回环地址的 sshd/测试服务，不修改用户的 SSH 配置或已有主连接。测试覆盖本地、远程、SOCKS5 流量、连续停启、应用进程重开、断线恢复、外部端口保护，以及目标服务正常/关闭时的手动检测结果。需要 POSIX 环境中的 `ssh`、`sshd`、`ssh-keygen`、`lsof`。

```bash
STELLAR_SSH_INTEGRATION=1 QT_QPA_PLATFORM=offscreen .venv-build/bin/python -m pytest tests/test_openssh_forward_integration.py -v
```

默认完整测试会跳过该套件；显式启用后，依赖缺失或 SSH 服务启动失败均视为失败，不会静默跳过。Linux CI 单独安装依赖并运行该套件。Windows 不支持 ControlMaster，因此跳过。手动检测只确认 TCP/SOCKS5 可连接性，不验证业务协议或登录；远端 TCP 检测需要可执行命令及 Python，否则结果为“无法确认”。

These opt-in tests run real OpenSSH against isolated loopback services and temporary keys/configuration. They do not modify user SSH configuration or existing masters. Linux CI runs them separately; Windows skips them because it has no ControlMaster support. Explicitly enabled tests fail when required tools or the test SSH server are unavailable.

## 代码签名与公证 / Code signing & notarization (macOS)

`build.sh` 自动探测钥匙串里的 **Developer ID Application** 证书:有则签名
(Hardened Runtime + `entitlements.plist`),再尝试公证 + 盖章(stapling),
DMG 也会签名;没有证书就照旧产出未签名包,流程不变。

本地机器一次性配置公证凭据(app 专用密码在 appleid.apple.com 生成):

```bash
xcrun notarytool store-credentials stellar-notary \
  --apple-id <AppleID邮箱> --team-id 3QCL9WNFBB --password <app专用密码>
```

CI(GitHub Actions)需要 4 个 repo secrets(Settings → Secrets → Actions):

| Secret | 内容 |
|--------|------|
| `MACOS_CERT_P12` | 证书 + 私钥导出的 `.p12` 文件 base64(见下) |
| `MACOS_CERT_PASSWORD` | 导出 `.p12` 时设置的密码 |
| `NOTARY_APPLE_ID` | Apple ID 邮箱 |
| `NOTARY_PASSWORD` | 该 Apple ID 的 app 专用密码 |

导出 `.p12`:钥匙串访问 → 我的证书 → 右键 "Developer ID Application: ..." →
导出(选中证书会连带私钥),设一个密码;然后:

```bash
base64 -i cert.p12 | pbcopy   # 粘贴到 MACOS_CERT_P12
```

或者一条命令写全 4 个 secrets(交互式输入密码,凭据只经 gh 直达 GitHub):

```bash
scripts/setup_ci_signing_secrets.sh ~/Desktop/cert.p12
```

如果签名证书仍有效、只有公证凭据失效，可仅更新两个公证 secrets：

```bash
.venv-build/bin/python scripts/update_ci_notary.py --apple-id <AppleID邮箱>
```

脚本通过 macOS 隐藏输入框接收 App 专用密码，先向 Apple 验证，再经标准输入更新
`NOTARY_APPLE_ID` 和 `NOTARY_PASSWORD`；不改动签名证书 secrets，不打印或落盘密码。
Release 作业会在提交公证前检查公证凭据；重跑时不会覆盖已正式发布版本的附件。

验证签名/公证是否生效(模拟用户首次下载):

```bash
spctl -a -t exec -vv "dist/Stellar Smart Terminal.app"
# 期望输出: accepted, source=Notarized Developer ID
```

相关文件:`entitlements.plist`(Hardened Runtime 豁免)、`smart_terminal.spec`
(`MACOS_CODESIGN_IDENTITY` 环境变量传入身份)、`.github/workflows/release.yml`
(证书导入步骤)。

## 发布新版本 / Release

以发布 `v1.6.0` 为例:

### 1. 更新版本号

三处需要一致:

- `smart_terminal.spec` — `CFBundleShortVersionString` 和 `CFBundleVersion`
- `pyproject.toml` — `version`

DMG 文件名里的版本号由 `build.sh` 自动从 spec 读取,不用手改。

```bash
git add smart_terminal.spec pyproject.toml
git commit -m "chore: bump version to 1.6.0"
```

### 2. 打包并生成 zip

```bash
./build.sh
# zip 作为 DMG 之外的备选下载(ditto 保留 .app bundle 结构,不能用普通 zip 命令)
ditto -c -k --keepParent "dist/Stellar Smart Terminal.app" \
    "dist/Stellar-Smart-Terminal-v1.6.0-macOS-arm64.zip"
```

可挂载 DMG 检查内容:

```bash
hdiutil attach dist/Stellar-Smart-Terminal-v1.6.0-macOS-arm64.dmg -nobrowse -readonly
ls "/Volumes/Stellar Smart Terminal/"   # 应有 .app 和 Applications 软链接
hdiutil detach "/Volumes/Stellar Smart Terminal"
```

### 3. 打 tag 并创建 Release

```bash
git push origin main
git tag -a v1.6.0 -m "v1.6.0"
git push origin v1.6.0

gh release create v1.6.0 \
    dist/Stellar-Smart-Terminal-v1.6.0-macOS-arm64.dmg \
    dist/Stellar-Smart-Terminal-v1.6.0-macOS-arm64.zip \
    --title "v1.6.0" --notes-file /tmp/release_notes.md
```

发布说明以英文为主。标题、摘要、主要变更和下载说明先用英文完整写出，方便直接分享；简体中文译文统一放在英文正文之后。定稿保存在 `docs/releases/<tag>.md`。

起草可用脚本自动分组(产出的是草稿,发布前必须手工润色成面向用户的说明):

```bash
python3 scripts/draft_release_notes.py --version v1.14.0 -o /tmp/release_notes.md
# 默认取「最近一个 tag..HEAD」;跨版本用 --since v1.12.0 指定起点
```

补传/更新已有 release:

```bash
gh release upload v1.6.0 dist/xxx.dmg          # 追加产物
gh release edit v1.6.0 --notes-file notes.md   # 更新说明
```

## 应用内更新 / In-app updates

设置 ⚙ 菜单 →「检查更新…」(app_updater.py):查 GitHub Releases 最新 tag,
打包版可一键「下载并安装」——
- macOS:下载 `*-macOS-arm64.zip`、ditto 解压、等应用退出后分阶段换包
  (失败自动回滚)并重启;
- Windows:下载 `*-windows-x64-setup.exe`,等应用退出后 `/SILENT /NORESTART`
  静默原地升级(installer.iss 固定 AppId + PrivilegesRequired=lowest,无 UAC)
  并重启;
- Linux:下载 `*-linux-amd64.deb`,等应用退出后 `pkexec apt-get install`
  原地升级(弹一次系统授权密码框——deb 装进系统目录需要 root,这是发行版
  安全模型;无 polkit 的环境自动放弃、旧版保持完好)并重启;
- 源码运行退化为打开发布页。
运行时版本:mac 读自身 Info.plist,Windows/Linux 冻结版读随包的
pyproject.toml(spec datas 已包含),源码运行读仓库 pyproject——发版无需
额外维护版本号。**依赖每个 release 都带对应平台产物**(CI 已自动上传)。
注:应用自身进程下载的文件不带 quarantine 标记,未签名状态下换包重启不会再
触发 Gatekeeper;换包脚本仍带 `xattr -dr` 兜底。

## 已知限制 / Known limitations

- **未签名/未公证**:用户首次打开会被 Gatekeeper 拦截(macOS 15 Sequoia 起右键 → 打开已失效),需到 系统设置 → 隐私与安全性 → 仍要打开(Open Anyway),或执行 `xattr -cr "/Applications/Stellar Smart Terminal.app"`。彻底解决需要 Apple Developer 账号($99/年)做 codesign + notarytool 公证。
- **仅 arm64**:PyInstaller 跟随构建机架构,Intel 包需在 Intel Mac 上另行构建。
- 用户数据(配置、历史、书签)写在 bundle 外的用户目录,升级覆盖安装不会丢失。
- **子程序权限 / 责任进程**:在终端里启动的程序用麦克风/摄像头/语音识别等受保护资源时,权限归属到发起进程(本 `.app`),须由 `smart_terminal.spec` 的 `info_plist` 声明 `NS*UsageDescription`(已声明 29 项),否则子进程调用即闪退。屏幕录制/辅助功能/完全磁盘访问/输入监控四类无 plist 键,需用户手动授权。完整说明见 [docs/macos-permissions.md](macos-permissions.md)。
