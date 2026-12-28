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

**现代影音站，极简无框工作台。** 影院以作品海报和清楚的播放流程为视觉中心；其他管理页让真实任务、配置和状态成为主面。

系统中文字体、舒适留白、午夜蓝画布和暖金主动作构成统一语言。界面不堆卡片，不靠硬边框拼格，不用大阴影四卡 KPI。影院允许海报提供丰富色彩，管理页以柔和底色、极淡横线和明确字阶组织内容。页面状态与业务交互见[页面行为](docs/web/page-behavior.md)，用户目标见[产品说明](PRODUCT.md)。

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

片库与发现提供全部、电影、剧集、综艺分类和本地片名筛选。整页 `cinema-poster-grid` 桌面五列、961–1220px 四列、361–960px 三列、320–360px 两列。搜索集中在最宽 560px 宽的 `#cinemaSearchSheet`；结果以容器宽度排两列，内容区达到 440px 时三列，文字封面的首字和片名按卡片容器缩放。封面 2:3、12px 圆角，下方片名单行截断并显示年份/类型；海报整卡可点击、有键盘焦点，评分与保存徽标预留独立空间。

真实 TMDB 海报与六种确定性深色封面混排。竖版无图封面按标题/ID 映射午夜蓝、深松青、暗黛紫、暖岩棕、深海绿、炭墨灰，显示排版首字、片名与类型，缺失/失败均不写灰白框“暂无海报”。hover 上浮 3px、柔和下落阴影；reduced-motion 取消位移。`#cinemaLibraryTable` 与 `#cinemaSearchTable` 保留为语义列表 ID。候选源、包内文件与网盘直搜仍使用清楚的无图分隔记录。

## Cinema detail and playback

选季、播放条和任务恢复的状态变化见[详情与片库](docs/web/page-behavior.md#详情片库与追更)。

宽度至 730px 时，海报右侧只放元数据、标题与简介。点播与手动查源在海报下横跨两列，保留按钮文案和至少 44px 触控高度。锁源信息与选集之间保持紧凑间距，分集按钮滚动定位时为吸顶条和底栏预留空间。

Hero 以极轻微渐变柔面承托大圆角海报、片名、年份/类型与简介，当前唯一主动作是“一键智能点播”。手动查源、追更、维护用柔和轻按钮。桌面作品与选集在左，四步点播面在右。右侧面板只在首行内吸顶，避免盖住下一行的候选分享和操作。960px 及以下按同样顺序单列。

## Management pages

长列表的搜索与筛选使用不透明主题背景的局部吸顶条，避开全局顶栏：片库本地筛选与四分类合为同一区域；候选匹配/画质、季集与版本、转存状态/片名、维护能力及已登记作品搜索仅在各自列表范围内常驻。配置分节、待上架和任务页签吸顶时也须保留实心背景。转存翻页成功后按实际顶栏和筛选条高度显示首条记录；滚动中切影院分类也回到列表开头。包内文件页签和识别记忆查询吸附在弹窗滚动体内。高度不超过 500px 的视口中，页面筛选和记忆查询恢复正常流，给结果与输入键盘留空间，不把保存或危险操作统一吸顶。整页左右留白不应用到直接子级的 `dialog`，业务弹窗继续由公共组件约束宽度和内部间距。

转存页用一组状态选项和片名搜索。宽屏并排，手机上状态在前、片名和提交按钮同行在后。每条任务的状态独占右列，展开「更多」时三项操作保持原位。详情次要动作占用真实网格行，不依赖海报宽度的负边距；电影版本独占整行。触屏/窄屏编辑字段为 16px，正文仍使用原有字号体系。viewport、安全区和顶栏吸顶偏移配套；业务弹窗锁定背景滚动，底部安全区计入内部滚动内容，短横屏限制标题和整体高度。实现与验收入口见 [筛选与 H5 布局](docs/web/filter-mobile-layout.md)。

## 多网盘配置布局

配置按基础连接、网盘接入、订阅与入口组织，顶部轻导航只在页内定位。账号接入在前，高级驱动维护默认收起；不把九个相似账号/驱动入口平铺成同等优先级。账号项显示未保存、处理中或最近实际反馈；字段按账号凭据、原生目录及 OpenList 读写映射分组，字段说明独立关联，正常字重。

## Components and motion

`.button-primary` 实心强调、无硬边、微阴影，按压 scale(.98)；`.button-secondary` 柔和 `--bg-subtle`、无边框、hover 微深；ghost/subtle 透明文字按钮，hover 出现柔底；danger 淡红底与清楚红字。所有控件有 hover/focus/active/disabled/loading，桌面至少 36px、触屏/窄屏至少 44px。

过渡只用于状态与操作反馈，约 150–200ms，精确声明属性；不编排管理页入场，不让频繁切换等待动画。reduced-motion 取消位移/缩放。原生 dialog 保留对象、范围、后果与具体动词，支持取消/Escape/焦点恢复；危险确认不得省略。

业务弹窗桌面居中，720px 及以下为最高 85dvh 的底部抽屉；头部固定于滚动内容上方，主体独立滚动，保留安全区、关闭按钮、Escape、遮罩关闭及触发控件焦点回退。入场桌面 180ms 缩放透明度、手机 220ms 位移透明度，reduced-motion 仅透明度。更多操作用独立 flex 容器对齐，手机改为等宽两列，候选动作使用至少 44px 的柔和表面。
