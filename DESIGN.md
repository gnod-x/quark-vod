---
name: "Quark VOD 客厅影院（方案 A）"
description: "全幅客厅影院点播舞台与极简无框管理工作台"
colors:
  bg-canvas: "#f6f7fa"
  bg-surface: "#ffffff"
  bg-subtle: "#edf1f6"
  bg-field: "#f1f4f8"
  bg-rail: "#f6f7fa"
  bg-player: "#101925"
  rail-text: "#526175"
  rail-active: "#ffffff"
  ink: "#101925"
  ink-muted: "#526175"
  ink-subtle: "#5e6d82"
  line: "rgb(16 25 37 / .12)"
  line-strong: "rgb(16 25 37 / .22)"
  control-border: "rgb(16 25 37 / .16)"
  accent: "#8e5e19"
  accent-action: "#f0c97e"
  accent-hover: "#714a13"
  accent-soft: "rgb(180 122 38 / .14)"
  accent-ink: "#1d2230"
  good: "#167450"
  good-soft: "rgb(22 116 80 / .12)"
  warn: "#9a5a1a"
  warn-soft: "rgb(154 90 26 / .14)"
  danger: "#b33d46"
  danger-soft: "rgb(179 61 70 / .12)"
  focus: "#8e5e19"
  dark-bg-canvas: "#101925"
  dark-bg-surface: "#192639"
  dark-bg-subtle: "#26364b"
  dark-bg-field: "#162233"
  dark-bg-rail: "#101925"
  dark-rail-text: "#b9cadd"
  dark-rail-active: "#192639"
  dark-ink: "#f7f8fb"
  dark-ink-muted: "#b9cadd"
  dark-ink-subtle: "#8fa6bf"
  dark-line: "#35475b"
  dark-line-strong: "rgb(185 202 221 / .28)"
  dark-control-border: "rgb(185 202 221 / .2)"
  dark-accent: "#ffe1a9"
  dark-accent-hover: "#ffebbf"
  dark-accent-soft: "rgb(255 225 169 / .14)"
  dark-accent-ink: "#202434"
  dark-good: "#7ee2b8"
  dark-good-soft: "rgb(126 226 184 / .14)"
  dark-warn: "#ffc08b"
  dark-warn-soft: "rgb(255 192 139 / .16)"
  dark-danger: "#ff9c9c"
  dark-danger-soft: "rgb(255 156 156 / .16)"
  dark-focus: "#ffe1a9"
typography:
  headline:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "26px"
    fontWeight: 650
    lineHeight: 1.35
    letterSpacing: "-.02em"
  title:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "18px"
    fontWeight: 650
    lineHeight: 1.45
  form-section:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "16px"
    fontWeight: 600
    lineHeight: 1.45
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.65
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "13px"
    fontWeight: 550
    lineHeight: 1.55
  meta:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "12px"
    lineHeight: 1.55
  data:
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "12px"
rounded:
  brand-bar: "3px"
  data-badge: "4px"
  scrollbar: "6px"
  control: "10px"
  inset-tab: "9px"
  brand: "10px"
  surface: "12px"
  dialog: "16px"
  pill: "999px"
spacing:
  space-1: "8px"
  space-2: "16px"
  space-3: "24px"
  space-4: "32px"
components:
  topbar:
    backgroundColor: "{colors.bg-surface}"
    height: "76px; <=730px: 58px; plus safe-area inset"
  desktop-rail:
    backgroundColor: "{colors.bg-rail}"
    width: "190px"
    breakpoint: "960px"
  button-primary:
    backgroundColor: "{colors.accent-action}"
    textColor: "{colors.accent-ink}"
    rounded: "{rounded.control}"
    height: "44px"
  button-secondary:
    backgroundColor: "{colors.bg-subtle}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    height: "44px"
  input:
    backgroundColor: "{colors.bg-field}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    height: "44px"
  chip:
    backgroundColor: "{colors.bg-subtle}"
    textColor: "{colors.ink-muted}"
    rounded: "{rounded.pill}"
    height: "24px"
  surface:
    backgroundColor: "{colors.bg-surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.surface}"
  playback-status:
    backgroundColor: "{colors.bg-subtle}"
    textColor: "{colors.ink}"
    rounded: "{rounded.surface}"
---
# Design System: Quark VOD 影视工作台

## Overview

**现代影音站，极简无框工作台。** 影院以作品海报和清楚的播放流程为视觉中心；其他管理页让真实任务、配置和状态成为主面。用户已经否定上一版过度紧凑的后台外观，本契约替代旧的无图片库、硬框指标格和压扁间距。

系统中文字体、舒适留白、午夜蓝画布和暖金主动作构成统一语言。界面不堆卡片，不靠硬边框拼格，不用大阴影四卡 KPI。影院允许海报提供丰富色彩，管理页以柔和底色、极淡横线和明确字阶组织内容。数据与安全事实以 `PRODUCT.md`、源码和测试为准；源码截图通过不代表部署、真实云写或设备播放通过。

## Color and surfaces

方案 A 默认使用客厅影院的深海午夜蓝。Token 与配套浅色主题如下：

| Token | 深色方案 A | 浅色主题 |
| --- | --- | --- |
| 主区 `--bg-canvas` | `#101925` | `#F6F7FA` |
| 柔面 `--bg-surface` | `#192639` | `#FFFFFF` |
| 轻面 `--bg-subtle` | `#26364B` | `#EDF1F6` |
| 主文字 `--ink` | `#F7F8FB` | `#101925` |
| 辅助文字 `--ink-muted` | `#B9CADD` | `#526175` |
| 强调 `--accent` | `#FFE1A9` | `#8E5E19` |
| 实心动作 `--accent-action` | `#FFE1A9` | `#F0C97E` |
| 实心动作文字 `--accent-ink` | `#202434` | `#1D2230` |

深色影院保持海报作为视觉重心，管理面与影院共用这组表面、文字和状态语义。浅色主题使用白色主面、浅灰柔面与暖金强调，分隔线按主题降低对比度；输入使用柔底或极轻发丝边，聚焦显示清晰品牌色环。

成功、警告、危险各有成对语义前景与底色，同时保留状态文字与图标。正文与 placeholder 对比度至少 4.5:1，大字至少 3:1。`--accent` 用于文字强调；选中集数、步骤、状态筛选及文字选择使用 `--accent-action` / `--accent-ink` 配对，不能把浅色主题深金文字色当填充背景。默认焦点环 2px；caret 跟随主题。

## Typography and spacing

使用系统中文无衬线；等宽只用于标识、原始数据和测量。正文 14px、行高 1.65，说明与标签 12–13px，章节 16–18px，管理页面标题桌面 26px、影院 28px，手机分别 23px/24px；详情片名允许 28–30px。管理 KPI 当前为 30px、tabular-nums，标签在上且颜色较浅。指标之间自然留白，无外框、无竖向硬线。

主内容桌面内边距 20–24px，章节间距 20–24px；手机保留清楚分组与至少 44px 触控目标。高频列表桌面约 56–64px，每行用轻横线与 hover 柔亮区分；较多内容允许自然增高，不通过缩小字与行高挤压。记录保留摘要和主要动作，详情与编辑通过同条记录的入口打开业务弹窗。控件圆角 10px，海报 12px，轻面 12–16px，少量分类/状态小胶囊可用 999px。

## Shell and navigation

影院使用 `#cinema` 全宽壳层；管理工作台在宽于 960px 时展示 190px 左侧栏，按三组承载 11 个管理入口。顶栏为 76px，730px 及以下为 58px，另计顶部安全区；移动底部提供今日、片库、追更、管理入口。桌面顶栏提供今日、片库、发现、追更，以及搜索、管理、主题和全部功能按钮。首页 Hero 与顶栏共享 `cinemaHeroVisible`，详情或其他分类不保留 Hero 渐变和白色导航状态。Hero 上的主题按钮 hover 使用半透明浅色底与浅色图标；滚动离开 Hero 或进入其他视图后使用主题表面与文字色。

960px 及以下用遮罩抽屉，桌面全部功能使用 `#launcherPanel`。两者使用相同的背景 inert、可见后移焦、Tab/Shift+Tab 循环、Escape 和关闭回焦协议，原生业务弹窗出现时优先处理该弹窗。触发按钮的 `aria-controls` 指向当前模式的实际面板；手机管理图标有独立名称，待处理数量包含在辅助名称中。路由、稳定 ID、别名、深链与 dirty 提示继续保留。

控件默认最小 44px；只有宽于 730px 的精细指针模式允许 36px。顶栏图标同时约束宽和高；触屏平板使用 44px。不要在后续页面样式中直接把窄屏控件改回桌面尺寸。

## Cinema home

首屏根据可用高度保留片架入口。常规标题下，桌面 1440×900 可以看清第一排片目的图、片名和说明。手机宽度至 730px 时，有精选作品的首页将播放、选集与刷新排为一行。刷新保留“刷新片库”的可访问名称和 44px 触控区域。没有精选时只显示搜索和刷新。长标题允许换行，背景始终为浅色文字提供深色遮罩。底部导航当前页使用文本色 `--accent`。

首页横卡在标题下标注年份、类型及可用的季号或下期日期，图上保留评分与已保存标记。横卡和最近片目的无图缩略图只显示居中的首字。搜索结果中的竖版海报单独为标题和徽标留白，字号按海报容器宽度计算。

搜索弹窗第一行把放大镜和 16px 输入文字放在同一个圆角框内。聚焦时外层标签向内绘制一圈 2px 主题焦点线，输入本身不再叠加边框、描边或阴影。实心「搜索」按钮只显示文字，与输入框等高，最小高度 44px，间距 10px。AI 扩搜、直搜网盘与清除搜索在下一行。结果标题与首条记录之间留 10px。

精选作品通过“立即播放”和“选集 / 详情”进入内容。普通登录后直接显示目标页面，首次初始化仍提示完成基础连接配置。

影院详情的播放条显示当前作品、季集和状态。播放操作的滚动定位、提示位置和页脚留白使用同一组底部尺寸，包含移动导航及安全区。离开影院进入管理页时，已有任务改用顶栏的“点播任务”入口。小屏显示播放图标，辅助名称保留任务和作品名。展开可查看离开时的状态并选择“返回任务”，支持 Escape、点击外部收起和键盘回焦。

片库与发现提供全部、电影、剧集、综艺分类和本地片名筛选。整页 `cinema-poster-grid` 桌面五列、961–1220px 四列、361–960px 三列、320–360px 两列。搜索集中在最宽 560px 宽的 `#cinemaSearchSheet`；结果以容器宽度排两列，内容区达到 440px 时三列，文字封面的首字和片名按卡片容器缩放。封面 2:3、12px 圆角，下方片名单行截断并显示年份/类型；海报整卡可点击、有键盘焦点，评分与保存徽标预留独立空间。

普通搜索、AI 扩搜与网盘直搜在弹窗内部显示加载、失败和空结果；普通成功数量只由结果标题表达，纠错和网盘部分完成等补充信息仍保留。失败保留关键词供重试，当前错误显示期间隐藏快捷片目；编辑或删空关键词时取消旧搜索，清除旧反馈、结果和纠错信息，恢复站内匹配或最近片目。重开失败的搜索清除旧错误并保留关键词，成功结果重开后保留；刷新片库在请求开始时清除搜索状态，关键词保留；显式清除搜索同时清空关键词。迟到响应不能恢复旧结果或旧错误。关闭、卸载取消搜索框待执行的移焦回调。追更记录使用可收缩单列，连续英文长片名可换行，避免最小内容宽度撑宽页面。

真实 TMDB 海报与六种确定性深色封面混排。竖版无图封面按标题/ID 映射午夜蓝、深松青、暗黛紫、暖岩棕、深海绿、炭墨灰，显示排版首字、片名与类型，缺失/失败均不写灰白框“暂无海报”。hover 上浮 3px、柔和下落阴影；reduced-motion 取消位移。`#cinemaLibraryTable` 与 `#cinemaSearchTable` 保留为语义列表 ID。候选源、包内文件与网盘直搜仍使用清楚的无图分隔记录。

图片只允许 `https://image.tmdb.org/t/p/...`，精选背景图 `loading="eager"`，片卡 `loading="lazy"`，均使用 `decoding="async" referrerPolicy="no-referrer"`。CSP 保持 `img-src 'self' data: https://image.tmdb.org`，零外链字体/脚本与内联样式/脚本。本地 saved 海报复用 discovery 已读取 NFO 顶层 thumb，watching 复用已有日历元数据或同次精确 TV ID 海报；无额外文件读取、扫描或外网请求，缺图直接使用文字封面。

## Cinema detail and playback

宽度至 730px 时，海报右侧只放元数据、标题与简介。点播与手动查源在海报下横跨两列，保留按钮文案和至少 44px 触控高度。锁源信息与选集之间保持紧凑间距，分集按钮滚动定位时为吸顶条和底栏预留空间。

「我的片库」在标题下显示已加载数量与筛选后的作品总数。吸顶区提供本地搜索、类型、仅看已转存和排序。翻页按钮在最后一排海报下，加载下一页时保留已有海报。

「我的追更」的标题、待上架与日历入口和刷新同行。「在看作品」使用 2:3 竖版封面，同一作品按季分行，整行可打开季集。宽于 960px 时为双列，其他宽度单列。类型、季号和排期紧邻片名。长片名最多两行，完整标题保留在按钮的可访问名称中。

「追更日历」在顶部切换「有效排期 / 全部日历」。同日只显示一次日期，常见时段右对齐，完结季单列分组。有有效作品 ID 的整行用按钮直达对应季集，无 ID 的记录只展示信息。常规高度下页签和当前日期吸顶，短横屏回到普通文档流。

详情直接从作品卡开始，片名显示一次。从今日、片库、发现或追更打开作品后，使用浏览器后退会恢复来源栏目、焦点和滚动位置。从搜索结果进入详情时，第一次后退恢复搜索弹窗，第二次后退收起弹窗。选季、选集或切版本不增加返回步骤。

Hero 以极轻微渐变柔面承托大圆角海报、片名、年份/类型与简介，当前唯一主动作是“一键智能点播”。手动查源、追更、维护用柔和轻按钮。桌面作品与选集在左，四步点播面在右。右侧面板只在首行内吸顶，避免盖住下一行的候选分享和操作。960px 及以下按同样顺序单列。

视觉上仅有一套选季控件，保留可访问 `#cinemaSeason` select，右侧版本选择；删除重复季胶囊。下方为圆润数字选集网格，选中实心强调、hover 柔亮、已保存用微绿点与语义文字。点播面使用柔底无硬框，四步为检索候选、核验匹配、云端转存、播放就绪，只随真实状态更新，绝不伪造百分比。就绪后突出“立即试播”；`preserved` 明确未重验，不标记重新核验完成。

候选与包内文件按发丝线分隔：画质、来源轻彩胶囊、清楚标题、大小与检查状态、单行轻操作。手机固定为身份、大小/核验、横向动作三行，完整长信息可展开。换源、复制等低频操作仍在更多中，原安全确认与冻结协议不变。

## Management pages

转存、任务、搜索源和空间页使用无框指标组与同一主面，交互沿用候选分享：主面展示摘要，详情、编辑与检查结果在原生业务弹窗中操作。转存手机每条三行聚合，详情进入独立窗口，更多动作手机等宽两列；KPI 标签说明本页范围。搜索节点整行点击打开双列编辑与测速，未采样不能冒充健康。任务编辑打开 Cron/超时窗口，AI 设置另有入口；任务详情保留深链与浏览器历史。

作品维护保留三步：选择范围、选择能力、预检确认。28 项能力按分类排布为柔和浅底圆角项，状态点与语义文字同在，hover 高亮；桌面最多四列，手机两列。点击能力打开参数、四维状态与冻结预检窗口，关闭保留本页参数，同一能力重开继续编辑；范围变化仍作废旧预检。识别记忆和跳过规则从独立入口按需读取与编辑。

集成配置、通知、诊断、运行与空间、生命周期和追更日历按发丝线章节组织。基础连接、挂载、可选服务、Cookie、官方授权与集成偏好采用整行入口；通知保留主要配置，凭据移除与指南另开窗口。保护、黑名单与追更记录同样使用详情窗口。宽屏双列字段，手机一列；柔底输入配标准 label，保存栏、dirty 状态及错误在当前窗口就近显示。空间、连接和搜索检查发起即打开窗口，关闭继续检查，页面提供最近进度/结果/错误的重开入口。

编辑窗口关闭只收起内容，字段继续归属于原表单和 revision；Escape、遮罩和关闭按钮均不保存、不丢草稿。原生校验或任务自定义提交发现隐藏的无效字段时，主动打开对应窗口并聚焦字段。保存期间字段禁用，关闭入口保持可用；Sources 保存成功回到对应节点入口。页面离开仍由 dirty 守卫确认，409 保留输入。危险操作继续叠加原确认框，取消回到原操作按钮。模块映射见 [统一管理交互](docs/management-interactions.md)。

待上架与追更页通过“待上架 / 追更日历”页签切换单一列表，页签显示各自数量并吸附在全局顶栏下方。滚动中切换返回目标列表开头，无须经过另一份长列表。页签支持方向键、Home/End、选中状态与关联面板，刷新保留当前列表。720px 及以下每条作品标题在左，检查详情/查看安排按钮在右，状态与日期置于下方；隐藏重复“作品”“操作”标签，按钮至少 44px，长标题自然换行，详情继续使用原底部抽屉。

任务中心通过“执行记录 / 计划设置”页签切换长列表和调度/模型设置。页签吸附在全局顶栏下，切换后回到对应内容开头；刷新配置保留选中项。720px 及以下任务名与“查看详情”并排，范围摘要在其下，状态、时间和结果继续分行，详情按钮至少 44px。任务详情仍使用 `#tasks/<id>` 深链与原生底部抽屉。

长列表的搜索与筛选使用不透明主题背景的局部吸顶条，避开全局顶栏：片库本地筛选与四分类合为同一区域；候选匹配/画质、季集与版本、转存状态/片名、维护能力及已登记作品搜索仅在各自列表范围内常驻。配置分节、待上架和任务页签吸顶时也须保留实心背景。转存翻页成功后按实际顶栏和筛选条高度显示首条记录；滚动中切影院分类也回到列表开头。包内文件页签和识别记忆查询吸附在弹窗滚动体内。高度不超过 500px 的视口中，页面筛选和记忆查询恢复正常流，给结果与输入键盘留空间，不把保存或危险操作统一吸顶。整页左右留白不应用到直接子级的 `dialog`，业务弹窗继续由公共组件约束宽度和内部间距。

转存页用一组状态选项和片名搜索。宽屏并排，手机上状态在前、片名和提交按钮同行在后。每条任务的状态独占右列，展开「更多」时三项操作保持原位。详情次要动作占用真实网格行，不依赖海报宽度的负边距；电影版本独占整行。触屏/窄屏编辑字段为 16px，正文仍使用原有字号体系。viewport、安全区和顶栏吸顶偏移配套；业务弹窗锁定背景滚动，底部安全区计入内部滚动内容，短横屏限制标题和整体高度。实现与验收入口见 [筛选与 H5 布局](docs/filter-mobile-layout.md)。

## 多网盘配置与结果归属

配置按基础连接、网盘接入、订阅与入口组织，顶部轻导航只在页内定位。账号接入在前，高级驱动维护默认收起；不把九个相似账号/驱动入口平铺成同等优先级。账号项显示未保存、处理中或最近实际反馈；字段按账号凭据、原生目录及 OpenList 读写映射分组，字段说明独立关联，正常字重。

驱动可接单、账号启用、配置完整与只读检测通过分别描述，不能互相替代。基础就绪只说明夸克通道；其他盘分别配置、启用并检测。旧检测在配置保存、凭据提交或成功重读后标为历史，仍可重开，不能继续充当当前绿色结论。

不同配置子节共享页面级离页保护、dirty 提示和导航点，不相互清除。重新读取草稿先明确确认。跳转主要内容保持当前路由；同组页签支持方向键和单一 Tab 停靠。确认取消后恢复原动作；短暂禁用的入口解锁后恢复，但不抢走用户新焦点。短横屏确认正文独立滚动，标题与安全取消同时可见。完整协议见 [管理交互](docs/management-interactions.md)。

## Components and motion

`.button-primary` 实心强调、无硬边、微阴影，按压 scale(.98)；`.button-secondary` 柔和 `--bg-subtle`、无边框、hover 微深；ghost/subtle 透明文字按钮，hover 出现柔底；danger 淡红底与清楚红字。所有控件有 hover/focus/active/disabled/loading，桌面至少 36px、触屏/窄屏至少 44px。

过渡只用于状态与操作反馈，约 150–200ms，精确声明属性；不编排管理页入场，不让频繁切换等待动画。reduced-motion 取消位移/缩放。原生 dialog 保留对象、范围、后果与具体动词，支持取消/Escape/焦点恢复；危险确认不得省略。

## Security and acceptance

管理员令牌在登录提交后清空，不写入浏览器存储、Cookie、URL 或 DOM 属性。浏览器通过服务端发放的 HttpOnly 会话 Cookie 恢复登录。保留 epoch/Abort/generation、dirty 守卫、CAS/409、只写秘密、冻结预检、持久 save intent 与未知结果恢复。切作品/季集/版本卸载旧试播，跨页任务恢复完整上下文，登出不恢复旧任务。试播只接受同源 `/play` 且保留 BASE。

320–1440px 零横向溢出、精细指针桌面36px/触屏窄屏44px、零非预期 pageerror/console/HTTP 错误和 strict CSP 是持续门禁；故障注入场景须单独声明预期错误。Chromium 以六宽度×浅深×点播及11个管理路由和展开态验证，另以双浏览器覆盖弹窗、筛选和移动场景。截图只用合成海报与无图混合数据，不将合成片目写入产品。静态资源保持 10 个确定性资源。最新源码回归见 [影院界面验收](docs/web-ui-acceptance.md#2026-12-25-登录与跨页点播)，历史发行口径见 `docs/releases/3.7.0.md`。

## 影院就近操作反馈

候选分享的「查包内」即时打开原生 `#cinemaFiles`：检查中、匹配、缺失和失败均在弹窗呈现，关闭仅收起弹窗，候选行徽标与缺失文件门禁保留。包内文件点播会关闭弹窗；切作品、季集、版本会作废检查并关闭弹窗。`#cinemaReplacement` 收集换源原因，提交继续叠加既有危险 `#confirmDialog`；取消危险确认回到换源按钮，提交成功关闭换源弹窗。

业务弹窗桌面居中，720px 及以下为最高 85dvh 的底部抽屉；头部固定于滚动内容上方，主体独立滚动，保留安全区、关闭按钮、Escape、遮罩关闭及触发控件焦点回退。入场桌面 180ms 缩放透明度、手机 220ms 位移透明度，reduced-motion 仅透明度。更多操作用独立 flex 容器对齐，手机改为等宽两列，候选动作使用至少 44px 的柔和表面。

点播提交成功和失败使用全局 Toast，提交后在需要时滚动到点播进度，遵循 reduced-motion。复制同时保留本地通知与 Toast；局域网 HTTP 缺少 Clipboard API 时，通过无内联样式的隐藏 textarea 与 execCommand 降级，失败如实提示。CSP、稳定 ID、后端协议和危险确认步骤不变。
