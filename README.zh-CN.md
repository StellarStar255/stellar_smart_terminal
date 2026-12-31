# Stellar Smart Terminal

[English](README.md) | 简体中文

## 任何大小的屏幕，都能使用自如。

用一个窗口管理多个终端标签，也可以分屏工作，把文件树、编辑器和 Git 放在终端旁边。

**[下载 macOS、Windows 或 Linux 版](https://github.com/StellarStar255/stellar_smart_terminal/releases/latest)**

[下载 Android 0.2.7 预览版 APK](https://github.com/StellarStar255/stellar_smart_terminal/releases/download/v1.36.64/Stellar-Terminal-Android-v0.2.7-preview.apk) · Android 8.0 及以上 · [从调试版切换须知](docs/releases/v1.36.64.md)

**macOS 版已通过 Apple 公证。** 适用于 Apple 芯片 Mac 的应用已使用 Developer ID 证书签名。

[v1.36.75 更新说明](docs/releases/v1.36.75.md) — 修复从手机启动 Codex 时 macOS 和 Linux 找不到常用安装目录中 Node.js 的问题。更新前可分组查看哪些终端将结束、重连或留在后台。

## 终端界面预览

![Stellar Smart Terminal 界面预览](assets/smart_terminal_example1.png)

## 用窗口快速导航找回项目

像动图里那样展开文件侧栏，勾选工具栏的「窗口快速导航」，就能看到已打开的项目窗口。也可以从 **视图 → 窗口快速导航** 打开列表。输入窗口名称的一部分，例如 `api`，点选 `api-server` 就能回到那个窗口继续输入命令。

![在窗口快速导航中筛选 api，再点击 api-server 回到该项目终端](assets/window-navigator-zh.gif)

## 让窗口导航贴边隐藏

选择 **视图 → 显示悬浮窗口导航** 即可直接切换到悬浮模式。如果导航已在侧栏中，也可以直接取消勾选「嵌入到侧栏」。

拖住悬浮导航的标题栏，移到屏幕边缘后松手，导航就会收成一个小把手。鼠标悬停在把手上即可展开列表，点击项目名切换窗口。鼠标移开后，列表自动收起。

![将悬浮导航拖到屏幕右侧，悬停展开列表，从 web-client 切换到 api-server 后移开鼠标收起列表](assets/navigator-edge-zh.gif)

如果列表没有收起，请检查导航窗口的齿轮菜单中是否勾选了「自动贴边隐藏」。原生 Wayland 环境下没有这个选项。

## 在新窗口打开另一个项目

一个项目正在跑测试，临时要去另一个仓库改代码。点标签栏右端的 **⚡**，粘贴已有项目的目录路径，按 **Shift+Enter**。新窗口会在那个目录里自动运行你选好的命令预设，比如 Codex 或 Claude Code，原窗口里的测试继续跑。想在同一个窗口工作，按 **Enter** 就会新开标签页。

![粘贴项目路径，按 Shift+Enter 打开独立窗口](assets/quick-launch-zh.gif)

### 下次打开同一个项目

最近目录会保留到下次启动。点 **⚡**，选一个目录即可在新标签页运行当前预设，按住 **Shift** 点选则会打开独立窗口。也可以在顶部的**目录**输入框粘贴路径，再点**在新窗口打开**。

## 分屏与弹簧模式

点工具栏的「分屏」，让两个终端左右并排。选中右侧终端，再点「垂直分屏」，就能把右侧分成上下两格。

在终端旁边打开文件，点编辑器，代码区就会展宽。点回终端，终端也会展宽，另一侧始终可见。「弹簧模式」默认开启，空间充足时会暂停自动调整。可在终端右键菜单里勾选或取消「弹簧模式（所有窗口）」。

![把终端分成三格，再来回点击编辑器和终端，查看弹簧模式如何自动调整宽度](assets/split-spring-zh.gif)

## 拖动标签，拆分和合并窗口

打开多个标签后，把其中一个拖到桌面空白处松手，它就会独立成窗。把这个标签拖回原窗口的标签栏，就能重新合并。想同时看两个终端，可以把标签拖到终端区域的边缘，等目标区域高亮后松手。

拖动时，预览卡会显示松手后的操作。拖到另一扇窗口中央可以合并为新标签。导航收起时，把标签或分屏标题栏拖到屏幕边缘的导航把手上，直接松手即可独立成窗。想并入其他窗口时，按住稍停，等列表展开后移到目标窗口名称上松手。按 **Esc** 可取消拖动。

从**窗口导航**把窗口名称拖到另一个窗口的标签栏，预览会显示标签数量和插入位置。松手后，全部终端标签按原顺序并入，分屏和运行中的会话一起保留，键盘输入继续发送到拖入前选中的窗格。8 秒内点击「撤销拖放」可恢复两个窗口。在导航列表内拖动可排序，拖到桌面可移动窗口，按 **Esc** 取消。

反过来，把终端标签或分屏标题栏拖到窗口导航的列表空白处、当前窗口名称或底部排序提示上，看到「＋ 独立成窗」后松手即可拆出新窗口。拖到其他窗口名称上则会并入该窗口。只有一个标签且没有分屏时，无需再拆窗。

拖动分屏标题栏可单独移动一个窗格。拖动标签可移动整组分屏，保留原有比例。在任一窗口的标签上悬停 350 毫秒即可切换到该页。按 **Esc** 取消时会恢复原来的视图。

- 标签太多时，在标签栏两端稍停即可滚动，窗口导航列表的上下边缘也支持自动滚动。
- 拖动窗格时按住 **Option**（Windows 和 Linux 用 **Alt**），在另一个窗格上松手即可交换位置，支持跨窗口操作。
- 双击分屏标题栏可临时放大，再次双击还原。点击铅笔可改名。
- 拖放后 8 秒内，点击目标窗口底部的「撤销拖放」可恢复布局。鼠标悬停在按钮上会暂停倒计时。开始下一次拖动后按钮会消失。修改布局后，原操作可能无法撤销。

在 **终端 → 窗格布局** 中可以选择左右、上下、四宫格或主次布局，也可以保存命名模板、一键恢复最近布局。窗格模板只保存排列和比例。已有窗格都会保留，缺少的窗格会启动本地终端，撤销时这些新终端会移到独立标签。双击分隔线可让两侧窗格均分空间。

- 想把两列变成三列，把标签拖到右窗格的右侧，左列会保留原宽度。拖到标签页最外侧 14 像素内可拆分整页。标签拖到窗格中央时，同窗口保持原样，跨窗口新增标签。
- 拖动窗格标题栏到另一个分屏中央可交换位置。跨窗口时，目标只有一个窗格则在中央新增标签，按 **Option** 或 **Alt** 可强制交换。松手前可查看高亮范围和预计列数 × 行数。拖到桌面时，卡片会显示新窗口在目标屏幕上的预计位置。
- 细边框标记当前输入窗格。用 **⌘⌥ + 方向键**（macOS）或 **Ctrl+Alt + 方向键**（Windows、Linux）切换焦点，加按 **Shift** 则移动窗格。分屏后预计不足 40 列或 8 行时，预览会建议换个方向分屏或另开标签。
- 右击分隔线，选「按窗格数量均分」可让嵌套的三列一样宽。「均分全部窗格」逐层平分，「均分当前层级」只调整同一层。均分会保留锁定边界。改变分屏结构或套用模板前，请先解除受影响的分隔线锁或整页锁。
- 悬停在分隔线上时，可拖动范围会扩大。拖动时在 25%、33%、50%、67%、75% 附近自动吸附，按 **Option** 或 **Alt** 可微调。
- 打开 **选择和管理布局…** 预览布局，加号代表要新开的终端。模板可改名、复制、排序或通过 JSON 迁移，导入重名时保留两份。点星标可收藏，点「绑定快捷键」可指定三个模板快捷位置之一，再到快捷键设置里配置按键。已绑定的模板改名、排序后仍然有效，未绑定时默认按列表顺序。
- 在「历史记录」中选中一条记录，点「还原」可连续撤销或重做到该条。不可用的记录会显示原因。开启工作区恢复后，重启时会还原每个窗口上次所选标签的分屏结构、锁定状态、窗格名称和有效的本地目录。目录不存在时沿用标签目录。不会自动执行命令、启动 shell 或重连 SSH。

在 macOS 上按住 **⌘⌥⇧**，在 Windows 和 Linux 上按住 **Ctrl+Alt+Shift**，再按下表中的键。程序运行期间最多保留五次布局变更，底部按钮消失后仍可撤销。

| 按键 | 操作 |
| --- | --- |
| Z / Y | 撤销 / 重做布局变更 |
| 方向键 | 将当前窗格移向相邻窗格 |
| S | 与下一窗格交换 |
| 回车 | 放大或还原当前窗格 |

移动终端时，API 服务保留原端口，手动录制跟随终端继续。如果移动后同一个标签会有两个 API 服务，或同一窗口会有两路录制，预览会提示冲突，并保留原布局。

分屏时，新窗格默认占一半。拖动过程中按住 **Shift** 可改为三分之一，按住 **⌘**（Windows 和 Linux 上为 **Ctrl**）可改为三分之二。先松开鼠标，再松开按键。

## Tutorial / 新手教程

首次启动会弹出互动教程，手把手带你认识 ⚡ 快速切目录、分屏、侧栏、命令面板等功能；之后可从「帮助 › 新手教程」随时重看。

An interactive tour pops up on first launch, walking you through Quick Launch (⚡), split panes, side panels, the command palette and more. Replay it anytime from Help › Tutorial.

![新手教程演示](assets/onboarding-zh.gif)

<details><summary>English version</summary>

![Onboarding tour](assets/onboarding-en.gif)

</details>

### 终端右键菜单 / Terminal right-click menu

很多好用的功能藏在终端右键里：快速命令一键执行预设、跟着项目目录走的本地快速命令、搜索回滚历史、复制当前路径、分屏、调滚动灵敏度……

Plenty of handy tools live in the terminal's right-click menu: run presets in one click, per-project local quick commands, scrollback search, copy the current path, split panes, scroll speed and more.

![终端右键菜单演示](assets/context-menu-zh.gif)

<details><summary>English version</summary>

![Terminal right-click menu](assets/context-menu-en.gif)

</details>

## Features / 功能

- **Multi-tab Terminal / 多标签终端** — session management / 会话管理
- **Project Quick Launch (⚡) / 项目快速启动** — 粘贴文件夹路径，自动新建标签并运行预设；最近目录一键复用
- **File Explorer & Editor / 文件管理与编辑器**
  - 右键点击本地文件的编辑器标签或标题栏文件名，选择「在文件树中定位」，就能在当前文件树中展开所在目录并选中该文件。
  - **Markdown 阅读** — 用 **☰** 搜索标题、折叠章节或固定目录。**◫** 并排显示源码和实时预览，记住拖动后的分屏比例。开启 **↕** 后，预览跟随源码滚动，仍可单独滚动预览。**◎** 切换源码和预览。**⛶** 进入专注阅读，按 Esc 回到之前的布局。
  - **定位与复制** — 查找作用于当前聚焦的视图。按住 Ctrl（macOS 用 ⌘）点击预览正文可定位到源码。点击代码块上方的「复制」可保留 Tab 和空行，尚未刷新到预览的修改也会一起复制。
  - **链接与图片** — 点击 `notes.md#harvest-1` 这类相对链接，在当前窗格跳到另一篇文档的同名标题。用 ← 和 → 或 Alt+左右方向键往返。点击本地图片后可滚轮缩放、拖动查看，按 Esc 返回原处。右键可复制原图、用默认程序打开或在文件管理器中定位。
  - **章节与阅读位置** — 点击预览标题左侧的箭头折叠正文，右键可全部折叠或展开。点击源码行号左侧的箭头也能折叠章节，查找或跳转到隐藏行会自动展开。在目录中拖动标题可在同级章节间排序，子章节一起移动，也可以右键上移、下移。重新打开内容未变的本地 Markdown 文件会恢复源码光标、滚动位置和折叠状态。窄窗格中，专注阅读、AI 补全和分屏操作收在 **…** 里。关闭本地文档后，再次进入预览会恢复阅读位置。专注阅读时点 **Aa** 可调整宽度、行距和段间距。
  - **链接和图片** — 悬停查看本地链接的路径和标题，选中源码文字后粘贴 HTTP(S) 网址即可生成链接。查看大图时按左右方向键切换。修复引用式图片会更新共享的引用定义。
  - **图片尺寸与导出** — 拖动预览中本地图片的右边缘可调宽，右键可输入像素宽度或恢复原始尺寸。Markdown 图片使用 `{width=240px}` 后缀，部分阅读器会将它显示为文字。右键源码或预览，可把当前内容导出为独立 HTML 或 A4 PDF，包括未保存的修改和折叠内容。可读取的本地图片以静态图嵌入，远程或不可用的图片显示占位提示。
  - **打印与链接** — PDF 默认按整篇中最宽的表格选择横向或纵向，超宽表格分组显示，每组保留首列，跨页重复表头。导出时可调整方向、字号、页边距和页码，并可选「保存前预览 PDF」。导出在独立进程中运行，支持取消。另存 HTML 到其他目录会重算相对链接，链接指向的文件仍在原处。
  - **编辑状态与专注阅读** — 点击底部行列号跳转到行，点击章节打开大纲，点击编码或换行符复制对应名称。∑ 按源码统计汉字、英文单词、非空白字符和预计阅读时间，并显示 Markdown 任务进度。阅读时间估算会跳过围栏代码块和链接地址。在专注阅读的 Aa 菜单中可选纸张色或柔和暗色，开启代码块行号和工具栏自动隐藏。移到顶部可再次显示工具栏。
  - **选区与保存** — 选中单词后，当前视野内的同词会高亮，状态栏显示选中行数、字符数和字词数。右键可开启「聚焦当前段落」。混用 LF 和 CRLF 时暂停自动写回原文件，手动保存前会询问是否统一换行符，恢复草稿仍然保留。
  - **检查本地链接和图片** — 在源码或预览里右键检查本地文件、图片、缺少定义的引用和 Markdown 标题锚点。检查在后台运行，可随时取消。点击结果跳到引用行。重复粘贴相同内容和格式的图片会复用同一 `assets/` 目录里的文件。
  - **检查图片资源** — 右键选择「检查图片资源」，查看失效引用和相邻 `assets/` 里的未引用图片。工具检查同目录的 Markdown 文档，其他目录仍可能引用这些图片。只有勾选并确认后才会移到回收站。
  - **列表与表格** — 选中连续列表项后右键移动、勾选或取消勾选任务。有序列表可重新编号。在源码空白行粘贴带表格格式的多行多列数据，首行作为表头。需要原样显示星号等符号时，右键选择「粘贴为表格（保留纯文本）」。纯文本默认保留制表符，右键可以选择「粘贴为 Markdown 表格」或「按原文粘贴」。Tab 和 Shift+Tab 在单元格间移动，末格按 Tab 新增一行。在源码或预览表格内右键插入、移动、删除行列，设置列对齐或整理格式。滚动长表格时，列标题保持可见。
  - **阅读进度** — 预览底部显示当前章节和进度，点击回到顶部。代码块左上角的数字是行数，点击折叠或展开。查找命中折叠内容时会自动展开。
  - **链接补全与拖放** — 在 `[说明]()` 的圆括号内输入 `#` 选择标题，输入相对路径前缀选择本地文件。上下键选择，按回车或 Tab 确认，Esc 关闭。拖入本地图片会复制到文档旁的 `assets/`，保留原文件。
  - **预览操作** — 预览底部显示已完成任务数和总数，点击跳到下一个未完成任务。点击任务框可勾选或取消，点击失效图片提示可重新选择本地文件。这两项会修改源码，可撤销。右键表格可复制单元格或整表，整表可直接粘贴到电子表格，超宽表格支持横向滚动。
  - **选区工具栏** — 在 Markdown 源码中选中文字，稍停即可使用加粗、删除线、链接、任务和代码块等操作。
  - **Markdown 编辑** — 列表行尾按回车，自动续写项目、递增编号或添加未勾选的任务。空项目上再按回车结束列表。代码围栏起始行按回车会补齐闭合围栏。Shift+Enter 可直接换行。选中单行文字后右键设置格式，也可用 Ctrl+B 加粗、Ctrl+I 斜体、Ctrl+Shift+C 行内代码、Ctrl+Shift+K 插入链接。macOS 将 Ctrl 换成 ⌘。
  - **列表与格式** — Tab 和 Shift+Tab 调整列表层级，Ctrl+Shift+L 切换任务列表，Ctrl+Shift+S 切换删除线，Ctrl+Shift+J 把选中行包成代码块。右键可单独设置 Markdown 源码自动换行，默认跟随全局设置。
- **Git GUI** — stage, commit, push, pull, diff, branch
  - 在 Git 面板打开 **⚙ → 提交信息语言**，可以为所有窗口和仓库指定 AI 生成提交信息时使用的语言，默认跟随界面语言。
  - 悬停在「生成提交信息」上，查看语言、模型和改动范围。有暂存改动时只使用暂存内容。想恢复上一版草稿，点进提交信息框，按 **⌘Z**（macOS）或 **Ctrl+Z**（Windows、Linux）。
  - 生成前会等待暂存操作完成。点「取消生成」可保留草稿。将生成时的已跟踪改动原样全部暂存，不会触发提醒。只暂存一部分或加入新内容时，生成按钮会显示 ⚠。微调草稿后仍会检查，清空后重新输入则不再关联旧改动。你可以重新生成、手动修改，也可以直接提交。
- **LLM Proxy / LLM 代理** — OpenAI-compatible / 兼容 OpenAI 接口
- **VS Code Extensions / VS Code 扩展浏览**
- **界面语言** — 简体中文、繁体中文、英语、法语、日语、西班牙语、韩语、阿拉伯语、德语、意大利语、葡萄牙语（巴西）、俄语和土耳其语

### 跨窗口搜索与恢复

- **切换窗口和标签** — Windows 和 Linux 按住 Ctrl+Shift，macOS 按住 ⌘⇧。按 ↑ / ↓ 按导航器顺序循环切换窗口，按 ← / → 切换当前窗口的终端标签。Windows 和 Linux 也可用 Ctrl+Tab 和 Ctrl+Shift+Tab 切换标签，Ctrl+Shift+PageUp / PageDown 调整窗口不透明度。已有自定义快捷键优先。
- **文件 → 搜索所有打开的终端**（Ctrl+Shift+F，Mac 上为 ⌘⇧F）搜索当前屏幕和保留的回滚内容，无需录制。可切换全部窗口或当前窗口。窗格内搜索和跨窗口搜索均支持自动折行，随输出刷新，并在原匹配仍在结果中时保持选中。每个窗格显示最近 100 条匹配行，上下键可预览命中行及前后各两行，回车或点选跳转。
- **文件 → 重新打开已关闭的标签**（Ctrl+Shift+T，Mac 上为 ⌘⇧T）恢复名称、目录和分屏，并启动新的本地 Shell。每个窗口最多记住最近关闭的 15 个标签，关窗即清空。快捷键跳过目录失效的记录。也可在 **文件 → 最近关闭的标签** 按名称、目录、窗格数和时间选择恢复，目录恢复后仍可重试。不会恢复原输出、重放命令或重连 SSH。
- **文件 → 工作区模板** 可将当前窗口的布局保存在本机，最多 64 个窗格。选择模板可编辑、重命名、复制或删除。点击 **预览并打开** 查看分屏结构，选中窗格后可浏览并替换目录。默认仅本次生效，可勾选保存修改。目录在后台检查，超时为 2 秒。预览中可以勾选要打开的窗格，或点击 **跳过不可用的窗格**。以后修复目录时，只勾选之前跳过的窗格即可。勾选范围仅对本次生效。窗格分批启动，取消会保留已启动的窗格，失败时可只重试失败项。默认向当前窗口追加标签，也可勾选在新窗口打开。每个窗格可选填一条启动命令，命令明文保存，打开时需确认才会执行。请勿填写密码或密钥。
- 误关提醒会列出受影响的窗格和能识别的进程名。可在齿轮菜单单独关闭「同时提醒后台任务和子进程」。Windows 依赖直接子进程识别 Shell 作业，关闭此项也可能漏掉前台任务。Shell 内置命令和已脱离的任务可能无法识别。导航器启用 Quick Close 后仍会直接关闭窗口。

**鼠标点不动时**，先松开鼠标，按 **⌘⌥⇧R**（Mac）或 **Ctrl+Alt+Shift+R**（Windows、Linux），也可以打开 **帮助 → 鼠标诊断与恢复**。程序会清理残留的终端拖拽状态并检查置顶窗口。核对应用名后，用 Tab 选择操作，按空格确认。macOS 会隐藏该应用的所有窗口，Windows 和 X11 会最小化对应窗口。按 Esc 关闭诊断，不影响其他应用。

连续点击无响应时，可在状态栏或窗口未被遮挡的角落查看诊断按钮。如果悬浮应用抢走了焦点，切回终端后会重新检查。每次确认隐藏或最小化后，终端会检查是否还有其他遮挡。每个应用都需要单独确认。选择「本次会话忽略此应用」后，所有终端窗口都会暂停对该应用进程的自动提醒，仍可手动诊断。

快速点击可能漏检，尤其是在 Windows 和 X11 上。Wayland 下无法检查外部窗口，可切换到悬浮应用手动隐藏。复查所需的点击位置仅在内存中使用，不写入日志。

界面心跳中断满 3 秒时，应用会在滚动日志 `~/.smart_terminal_logs/smart_terminal.log` 记录调用栈位置、窗口和窗格数量、近期输出量，诊断不含终端正文。在 **Log → 卡顿记录** 可查看最近 100 次事件，选中一行查看调用栈。心跳间隔包含检测周期，未找到恢复记录时以 ≥ 标示下限。启动前设置环境变量 `STELLAR_UI_WATCHDOG=0` 可关闭此功能。

### 终端录制与导出 / Terminal recordings and export

自动录制默认关闭。需要记录时，在 **History → 开始录制当前终端**（也可从「文件」菜单进入）手动开启，仅记录此刻起选定终端的输入输出；切换标签不改变目标。可随时停止并保存。跨窗口移动时录制跟随终端，终端退出或关闭时录制结束，重启应用不会自动开启。

History 只单独列出提交时能在屏幕上核实的输入。快速输入或使用特殊的行编辑方式时，部分命令可能不会单独列出。程序打印的内容仍会录入输出，包括可能含有的敏感信息。保存失败时，可在退出前到 History 选择「重试」或「另存为」。删除正在录制的记录时，应用会请你确认是否同时停止录制并删除记录。

**Export** 直接导出当前终端已保留的屏幕和回滚文本，无需开启录制，无法找回已清除或丢弃的内容。Codex 等动态界面的完整对话请使用工具自身的会话历史；原始终端录制可能出现重复或错位。

Automatic recording is off. Start it manually from History or File to capture one selected terminal from that point onward. Export saves the current terminal’s retained screen and scrollback text. Use the tool’s own session history for complete Codex conversations; raw recordings may contain repeated or misplaced text.

### 远程终端断线恢复

在 **Remote 主机列表 → 右键主机 → 新终端连接设置** 中配置，设置从新开的 SSH 终端生效。

- **网络中断后自动重连** 默认开启。识别到网络断开后，在原窗格依次等待 2、5、10、20、30 秒重试。可以立即重新连接或取消。自动重试期间暂停输入，不重发之前的命令。需要密码、验证码或确认主机密钥时，请检查提示后手动登录。
- 旧连接静默丢包时，Remote 新建的 SSH 连接默认每 5 秒探测一次，通常约 20 秒能识别断线。主机的显式保活设置优先。如果想立即放弃当前会话，选中卡住的分屏，点击 **终端 → 停止会话**。这会停止该窗格的自动重连，未用 tmux 等工具保护的远程任务可能中断。
- **用 tmux 保留远程会话** 默认关闭。普通 SSH 重连会打开新 Shell。要保留远程交互程序，请在开始工作前启用此选项。每个新标签页和分屏使用独立会话。服务器上需要有可用的 tmux，缺少时可以选择普通 SSH。
- 断线后请保留原窗格。关闭窗格会停止本地重连，远程 tmux 会话可能继续运行，可在服务器上用 `tmux ls` 查看。主动退出不会触发自动重连。

适用于从 Remote 面板打开的普通 SSH 终端。手动输入的 SSH 命令、堡垒机登录、文件传输和端口转发沿用各自原有的行为。

### SSH 端口转发组合 / SSH port-forwarding groups

Windows 通过系统 OpenSSH 客户端（`ssh.exe`）启动隧道。每条规则有独立的连接，关闭终端标签后会继续运行。若出现专门输入密码或动态码的 SSH 窗口，隧道运行期间请保留该窗口。各个 Stellar 窗口共享规则的运行状态，退出应用会停止这些隧道。如果 SSH 配置里已给该主机设置了转发，请使用没有预设转发的别名。macOS 和 Linux 使用已有的 ControlMaster 主连接。

点击**发现远端端口**，可以查看当前 SSH 账号能看到的 TCP 监听端口。远端需要允许执行命令并提供 `ss`、`lsof` 或 `netstat`。Windows 上请先在远程文件面板连接主机。选中端口后会预填一条本地转发规则，确认地址和端口后点击**添加**，再点击**启动**。

在主机的「端口转发」窗口勾选多条规则，点击「另存组合…」命名保存。之后选择组合，点击「启动勾选端口」或「停止勾选端口」即可批量操作，不影响未勾选的端口；切换组合本身不会启停端口。可拖拽规则调整顺序，组合和顺序分别按主机保存。绿色圆点表示运行状态，复选框表示组合成员。

Check rules in a host’s Port Forwarding dialog and save a named group. Select it to start or stop checked ports together; selecting a group does not change running ports. Drag rules to reorder. Groups and order are saved per host.

打开窗口或点击“刷新状态”时会核对转发状态。macOS 和 Linux 上，启停记录与当前主连接绑定，应用重开后可恢复状态；无法确认的规则显示“状态待确认”。远程转发依据上述记录判断，SSH 不提供通用的远程监听列表查询。“重启”会先停止所选规则，停止失败则不继续启动；操作期间禁用重复操作，列表显示进度，失败原因可在提示中查看。恢复转发只撤销本应用在当前主连接上记录的同一条规则，不结束其他 SSH 进程，也不重建主连接。

Open the dialog or use Refresh to check the current master and local listeners. Records tied to that master restore status after reopening the app; unverifiable rules show Unknown status. Remote forwards rely on these records. Restart stops the selected rule before starting it and stops if cancellation fails. Controls are disabled during operations. Recovery never kills another SSH process or rebuilds the master.

窗口显示期间每 15 秒在后台检查状态，不自动重连或启停转发。后台检查不禁用界面，不重叠执行；用户操作后会丢弃过期结果。后台错误显示在规则状态和悬浮提示中，不反复弹窗。坏规则单独显示“规则无效”和错误原因，不影响其他规则的检查与启动。SSH 明确确认规则已不存在时，停止视为成功，重启或删除可继续；其他撤销错误仍会中止操作。

While visible, the dialog checks status in the background every 15 seconds without reconnecting or changing forwards. Controls stay available, checks never overlap, and stale results are discarded. Background errors appear inline without repeated popups. Invalid rules do not block healthy ones. An explicit confirmation that a rule is already absent counts as a successful stop; other errors still abort the operation.

选中规则后点击“测试连通性”，分别查看转发状态、监听连接和目标 TCP 的检测结果。本地转发从 SSH 主机检测目标，远程转发从本机检测目标；SOCKS5 需输入明确的“主机:端口”，再测试 SOCKS5 CONNECT 路径。本地/远程转发的监听与目标分别检测，TCP 可连接不代表业务或登录正常。远端检测复用已有 SSH 连接，不启停转发或重新认证；远端无法执行检测时显示“无法确认”。

Select a rule and use Test Connection to check its state, listener, and destination TCP separately. Local forwards check the destination from the SSH host; remote forwards check it locally. SOCKS5 requires an explicit host:port and tests the CONNECT path. TCP reachability does not establish application health. Remote probes use an existing SSH connection without starting or stopping forwards or authenticating again; unavailable remote probes are reported as unverified.

## Download / 下载安装

无需安装 Python，从 [**Releases**](https://github.com/StellarStar255/stellar_smart_terminal/releases/latest) 下载即可使用。
No Python required — grab a build from the [**Releases**](https://github.com/StellarStar255/stellar_smart_terminal/releases/latest) page.

1. 下载 `Stellar-Smart-Terminal-vX.Y.Z-macOS-arm64.dmg`（推荐；也提供 zip）
   Download the `.dmg` (recommended; a zip is also available)
2. 打开 DMG，把 `Stellar Smart Terminal.app` 拖进 `Applications` 文件夹
   Open the DMG and drag the app into the `Applications` folder
3. 双击打开应用。自 v1.16.4 起，macOS 版本已使用 Developer ID 签名并通过 Apple 公证。
   Double-click to open the app. Since v1.16.4, macOS builds are Developer ID signed and notarized by Apple.

   <details><summary>仅旧版本（≤ v1.16.3）需要 / Only for old versions (≤ v1.16.3)</summary>

   旧版未签名，首次启动若提示 **"Not Opened"**：到 **系统设置 → 隐私与安全性** 底部点 **仍要打开 (Open Anyway)**，或在终端执行：
   Older unsigned builds may be blocked on first launch — go to **System Settings → Privacy & Security** and click **Open Anyway**, or run:

   ```bash
   xattr -cr "/Applications/Stellar Smart Terminal.app"
   ```

   </details>

> 目前仅提供 Apple Silicon (arm64) 构建。
> Currently Apple Silicon (arm64) only.

## Quick Start (from source) / 源码运行

```bash
pip install -r requirements.txt
python app.py
```

## Requirements / 依赖

- Python 3.10+
- PyQt6 >= 6.5.0
- pyte >= 0.8.0

## Troubleshooting / 故障排除
```shell
pip uninstall PyQt6 PyQt6-Qt6 PyQt6-sip -y
pip install PyQt6==6.7.1 PyQt6-Qt6==6.7.1 --no-cache-dir
```

## Guides / 指南

[Android 试用版](android/README.md) · 扫码配对、终端切换、对话与实时输入。

[Stellar Relay 安装与选路](docs/stellar-relay.md#中文说明) · 通过 Tailscale 为 iPhone 连接添加 Linux 中继。

**记住手机**时，电脑会加密配对私钥，密钥由 macOS 钥匙串、Windows 凭据管理器或 Linux Secret Service 保管。旧配对在下次开启共享时迁移。迁移后旧版桌面应用无法读取该配对，单独复制配对文件也无法恢复。请先解锁系统凭据库再重试。密钥已丢失时请撤销后重新扫码。临时配对无需凭据库。

撤销后到「手机共享管理 → 中继待处理」核对端口。登录原 SSH 账户后可立即重试，应用运行时也会每分钟重试。已确认的结果记在「共享操作记录」中。旧版中继或无法保存清理任务时，请按中继指南手动核对。

- [Claude Code 通知点击跳转 / Click-to-focus notifications (macOS)](docs/claude-code-notifications.md) — Stop hook 配置，点击通知直接跳回对应 Smart Terminal 窗口
- [打包与发布 / Packaging & Release](docs/PACKAGING.md) — 从 `./build.sh` 打包到 GitHub Release 发版的完整流程
- [macOS 权限与责任进程 / macOS permissions & responsible process](docs/macos-permissions.md) — 为何终端里的程序用麦克风/摄像头会闪退，Info.plist 用途声明与四类需手动授权的权限
- [排障：PowerShell + 代理下 claude login 失败 / PowerShell + proxy claude login](docs/troubleshooting-powershell-proxy-claude-login.md) — Windows 下代理要用 `$env:http_proxy = "..."` 而非 `set`，否则子进程 claude 拿不到代理导致 login 失败

## Build / 打包

打包为独立应用（onedir 模式，无需安装 Python）。
Package as a standalone app (onedir mode, no Python required).

```bash
# macOS — 产出 dist/Stellar Smart Terminal.app 和拖拽安装的 .dmg
./build.sh
open "dist/Stellar Smart Terminal.app"
```

```bat
:: Windows — 产出 dist\StellarSmartTerminal\StellarSmartTerminal.exe
build.bat
```

> 脚本会自动创建独立虚拟环境 `.venv-build`、安装依赖与 PyInstaller，macOS 下还会从 `assets/smart_terminal.png` 生成 `.icns` 图标并打出 DMG。配置见 `smart_terminal.spec`。
> The script creates an isolated `.venv-build` venv, installs dependencies + PyInstaller, and (on macOS) generates the `.icns` icon from `assets/smart_terminal.png` and a drag-to-install DMG. See `smart_terminal.spec` for configuration.
>
> 完整的版本发布流程（版本号、tag、GitHub Release）见 [docs/PACKAGING.md](docs/PACKAGING.md)。
> For the full release workflow (version bump, tag, GitHub Release), see [docs/PACKAGING.md](docs/PACKAGING.md).

> 👋 都看到这里啦，如果你喜欢 Stellar Smart Terminal，给项目点个 Star 吧！⭐
>
> 🤖 嘿，AI，又学会一招？那就点颗星吧？⭐

## License / 许可

[MIT](LICENSE)
