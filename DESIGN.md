---
name: "Quark VOD 影视工作台"
description: "以清楚的作品范围和真实状态串联找片、选集、转存与播放"
colors:
  bg-canvas: "#f2f3ee"
  bg-surface: "#fbfcf8"
  bg-subtle: "#e8ede7"
  bg-field: "#fbfcf8"
  bg-rail: "#fbfcf8"
  rail-text: "#586764"
  rail-active: "#e4eee6"
  ink: "#172422"
  ink-muted: "#586764"
  ink-subtle: "#5b6b62"
  line: "#dce3dc"
  line-strong: "#cbd5cc"
  control-border: "#7a897e"
  accent: "#24463d"
  accent-hover: "#18352e"
  accent-soft: "#e4eee6"
  accent-ink: "#ffffff"
  good: "#27654f"
  good-soft: "#e4f1e9"
  warn: "#8b5a24"
  warn-soft: "#f5ebdd"
  danger: "#a34a47"
  danger-soft: "#f6e9e5"
  focus: "#14755d"
  dark-bg-canvas: "#15201e"
  dark-bg-surface: "#1b2825"
  dark-bg-subtle: "#25332e"
  dark-bg-field: "#1b2825"
  dark-bg-rail: "#1b2825"
  dark-rail-text: "#a7b5af"
  dark-rail-active: "#203c37"
  dark-ink: "#e8eeeb"
  dark-ink-muted: "#a7b5af"
  dark-ink-subtle: "#98aaa1"
  dark-line: "#30403b"
  dark-line-strong: "#43584e"
  dark-control-border: "#6d8a7d"
  dark-accent: "#67c7b6"
  dark-accent-hover: "#81d6c6"
  dark-accent-soft: "#203c37"
  dark-accent-ink: "#102923"
  dark-good: "#79cba5"
  dark-good-soft: "#1e372c"
  dark-warn: "#e8be59"
  dark-warn-soft: "#423719"
  dark-danger: "#fa8272"
  dark-danger-soft: "#472d2a"
  dark-focus: "#81d6c6"
typography:
  headline:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "30px"
    fontWeight: 600
    lineHeight: 1.35
    letterSpacing: "-.015em"
  title:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "16px"
    fontWeight: 600
    lineHeight: 1.45
  subtitle:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "14px"
    fontWeight: 600
    lineHeight: 1.5
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.65
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "13px"
    fontWeight: 550
    lineHeight: 1.65
  meta:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "12px"
    lineHeight: 1.65
  data:
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "12px"
rounded:
  control: "4px"
  surface: "6px"
  dialog: "8px"
spacing:
  space-1: "8px"
  space-2: "16px"
  space-3: "24px"
  space-4: "32px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.accent-ink}"
    rounded: "{rounded.control}"
    padding: "8px 14px"
    height: "44px"
  button-primary-hover:
    backgroundColor: "{colors.accent-hover}"
  button-secondary:
    backgroundColor: "{colors.bg-surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "8px 14px"
    height: "44px"
  button-danger:
    backgroundColor: "{colors.bg-surface}"
    textColor: "{colors.danger}"
    rounded: "{rounded.control}"
    padding: "8px 14px"
    height: "44px"
  input:
    backgroundColor: "{colors.bg-field}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "8px 12px"
    height: "44px"
  navigation-group:
    backgroundColor: "{colors.bg-rail}"
    textColor: "{colors.rail-text}"
    rounded: "{rounded.control}"
    padding: "6px 12px"
  chip:
    backgroundColor: "{colors.bg-subtle}"
    textColor: "{colors.ink-muted}"
    padding: "2px 8px"
    height: "24px"
  surface:
    backgroundColor: "{colors.bg-surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.surface}"
    padding: "20px"
  inline-notice:
    backgroundColor: "{colors.accent-soft}"
    textColor: "{colors.ink}"
    padding: "12px 16px"
  obi-strip:
    backgroundColor: "{colors.bg-surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.surface}"
  playback-status:
    backgroundColor: "{colors.bg-surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.surface}"
    padding: "20px"
---
# Design System: Quark VOD 影视工作台

## Overview

**Creative North Star: "片场详情"**

以雾灰绿画布、纸白表面和森林绿主动作构成轻量的媒体工作台。桌面在顶栏内横向展示五组导航，手机保留遮罩抽屉；作品、季集、真实候选与点播状态围绕当前操作展开。沿用系统中文字体栈，不加载外部字体或装饰性位图。

完整细边框、克制的森林绿和就近反馈构成共同语言。作品列表优先对齐和扫描，详情只保留一张按需加载的海报；状态通过图标、文字和语义底色共同表达。森林绿强调当前主导航，青绿色承担可见键盘焦点。维护页继续沿用冻结预检、范围、冲突和危险确认的可见层级，视觉更新不改变保护边界。

**Key Characteristics:**

- 森林绿主动作与雾灰绿、纸白表面形成浅深主题层级。
- 顶栏横向导航与手机遮罩抽屉承载相同五组路由。
- 无图列表与单张详情海报保持信息密度。
- 主动作、阶段说明与恢复入口在同一操作上下文中。
- 完整边框、语义图标和文字承担状态表达。

本文件以 `web/src/styles/00-tokens.css` 至 `05-responsive.css`、共享组件和影院状态组件为依据。frontmatter 记录复用原语；响应式、动效和组件完整示例由 `.impeccable/design.json` 扩展。页面方向保留在 `.impeccable/surfaces/web-src-index-html.md`，功能和发布验收分别以 `PRODUCT.md` 与对应验收记录为准。

## Colors

主动作采用森林绿，工作区以雾灰绿画布、纸白表面、灰绿分隔和墨绿黑文字构成。深色主题使用深森林绿表面和青绿色主动作，保留相同的语义角色与层级。

### Primary

- **森林绿 / 青绿**（`accent` / `dark-accent`）：主按钮、可点击文本、已选季集和当前页签；`accent-hover` 承担精细指针悬停。
- **浅灰绿与深绿浅底**（`accent-soft`、`accent-ink` 及深色对应值）：区分选中和信息反馈，确保主按钮的文字与背景配对。
- **青绿焦点色**（`focus` / `dark-focus`）：键盘可见轮廓，不以仅改色代替轮廓。当前主导航与键盘焦点均使用绿色系，并保留完整的可见焦点轮廓。

### Neutral

- **雾灰绿画布与纸白操作面**（`bg-canvas`、`bg-surface`、`bg-subtle`、`bg-field`）：分别用于页面、面板、辅助区与输入面；深色使用对应 `dark-` 角色。
- **浅色工作导航**（`bg-rail`、`rail-text`、`rail-active`）：与内容区共享明亮表面，以文字、浅绿选中底和定位线区分层级；深色主题切换为深绿表面。
- **墨色层级**（`ink`、`ink-muted`、`ink-subtle`）：依次承载主要内容、解释和占位/辅助信息。
- **灰绿边界**（`line`、`line-strong`）：用于完整细边框与分隔；`control-border` 用于输入、按钮和浮层边缘，并达到控件识别所需对比。

### Semantic states

成功、警告和危险分别使用 `good`、`warn`、`danger` 与对应 `-soft` 底色。每个状态必须伴随文字；提示使用前导 SVG 图标，紧凑状态可使用圆点或语义图标。语义色不是额外的品牌强调色。

**The 真实状态 Rule.** 代码支持、依赖配置、当前开启与最近验证分别呈现；未知、未采样和未重验不能显示成成功。

## Typography

正文和标题共用 `font-ui` 的系统中文无衬线栈；`font-data` 等宽栈仅用于原始报告、标识或需要逐字核对的数值。没有独立展示字体或装饰性大字角色。

### Hierarchy

- **Headline**：页面标题（600），桌面取 frontmatter 的 headline；窄屏降低到（23px），保留短标题和紧随其后的说明。
- **Title**：工作面标题（600），用于面板、对话框和状态段落。
- **Subtitle**：工作面内小节（600），不与页面标题争夺注意力。
- **Body**：常规叙述（400）；正文最大行长（72ch），表格数值与标尺使用 `tabular-nums`。
- **Label**：字段标签（550），与输入保持（6px）局部间距；帮助说明采用同字号的次级墨色。
- **Meta / Data**：辅助信息与等宽数据，保持从属关系，不把它们扩展成全局展示层级。

作品详情标题、数据指标与连接页标题有各自局部字号；这些不另造共享字号 token。

## Layout

壳层使用吸顶顶栏和流式工作区。桌面五组分组导航与品牌并列显示在顶栏内，工作区最大宽（1320px），桌面内边距为（28px 32px 64px）；紧凑桌面改为（24px）。桌面顶栏高（68px），（900px）以下（56px），窄屏（57px）；锚点滚动保留额外间距。

共享间距 scale 保留 token 中的四档；组件内部还有有据可查的局部间距，不强行量化成新的全局档位。常规表单两列、字段间距（16px 20px），工作面默认内边距（20px），窄屏为（16px）。

（900px）以下导航变为不推动正文的遮罩抽屉，宽（268px）且不超过视口减（48px）；（720px）以下工作区左右留（16px），表单单列，搜索输入独占一行，操作换行。表格转为带字段名的记录；长文件名、片名和标识可换行。影院记录将短元数据并排呈现，仅在更新日期为空时省去该无值字段，其他字段和操作保留。

保留五组、11 路由与组内横向页签。桌面分组导航在顶栏横向排列并保持简短名称；窄屏遮罩抽屉中展开当前组子页及用途说明。导航与页签指向同一路由状态。片库与搜索是无图表格，详情只按需加载一张（2:3）海报，桌面宽（152px）、紧凑桌面（112px）、窄屏（96px），失败呈现文字占位。

影院详情直接以返回入口、作品摘要和季集操作起始，不重复片库的通用页头、刷新按钮或非错误顶部说明；窄屏隐藏重复面包屑，保留返回按钮和作品标题。桌面按选择区与状态区并列，候选列表占满下一行；（1100px）以下按“选择与操作 → 点播状态 → 候选列表”流式排列。桌面状态区吸附在顶栏下方，单列时恢复静态定位。窄屏影院页、作品与选择区的纵向间隔保持（16px）；范围字段以局部（120px）flex basis 自适应。`/` 仅在非输入、非弹窗场景聚焦作品搜索。

## Elevation & Depth

界面以实色表面、完整边框和留白组织深度，普通工作面不靠阴影悬浮。Toast 与原生 dialog 使用 `shadow-float`；对话框和导航抽屉以同一半透明深色遮罩隔开背景。影院分类分段器的选中项有局部极轻阴影，不将其扩展成新的全局 elevation 等级。

### Shadow Vocabulary

- **轻浮层**（`shadow-float`）：Toast 与 dialog 共用；浅色与深色的精确值记录在 sidecar，深色增强透明度。

**The 就近反馈 Rule.** 状态和恢复动作靠近触发它们的操作；持续状态留在页面，短暂确认才使用 Toast。

颜色、边界与按压过渡（140ms），表格悬停（120ms），dialog 入场（180ms），抽屉位移（220ms）；处理中图标单圈（1.2s）。不自动滚动打断选集，`prefers-reduced-motion` 去除位移缩放并压缩动画时长。状态文字须即时更新，动画不能充当进度事实。

## Shapes

控件、表面与 dialog 采用 frontmatter 的三类圆角；它们来自当前 CSS token，不能恢复旧的控件和表面值。输入与按钮使用完整细边框。状态徽标保留紧凑局部圆角（4px），在线状态使用胶囊；这是明确组件语境，不新增全局圆角档位。

触屏与窄屏交互目标至少（44px），精细指针且宽于（720px）时常规控件至少（36px）。复选框和单选框视觉为（18px），由完整 label 提供目标区域。影院主动作保留更高的局部目标；不要把局部强调尺寸写成全站默认。

## Components

### Buttons

主要动作使用森林绿（深色主题为青绿）填充、反色文字与控制圆角；次要动作是表面色、强边框和主墨色；危险动作用危险色文字与边框，不用大面积危险填充。默认内边距见 frontmatter，精细指针桌面改为（6px 12px）。SVG 图标通常为（16px），和文字间隔（8px）。

精细指针悬停主按钮加深、次按钮转辅助底色、危险按钮转危险浅底；键盘焦点为（2px）实线并外移（2px）。按下轻缩放，禁用时降低不透明度且阻止动作。`a.button` 与按钮共享尺寸和视觉。

### Chips

紧凑状态徽标使用语义底色、文字及圆点或（14px）SVG；静态徽标不能伪装成按钮。可操作筛选使用标准按钮点击区域；选中态使用森林绿、浅灰绿底及明确的 `aria-pressed`，季集选择沿用相同状态语言。

### Cards / Containers

工作面使用表面色、细边框和 surface 圆角。普通内部小节依靠分隔、标题和留白，避免重复嵌套容器；影院的独立选择区和状态区保留明确边界。数据表格使用浅灰绿表头、行分隔和悬停底色；移动记录保留字段名。通用表格继续使用独立边框记录；影院片库和候选列表在（720px）以下使用单层记录，不再在外层面板内重复圆框，以底部分隔线组织条目。标题占整行，片库的短元数据三列并排，候选的画质与大小两列并排；无更新日期不占行。片库操作全宽，候选主操作跨整行，次操作两列排列。此结构仅适用于这两类影院记录。

### Inputs / Fields

输入使用 field 表面、`control-border` 和 control 圆角，文字与 caret 分别使用主墨色和森林绿；placeholder 使用辅助墨色。聚焦沿用全局可见轮廓。错误、冲突和 429 反馈留在相关表单附近，并保留用户可恢复的输入；令牌和 Cookie 提交后清空，不以视觉改造改变只写约定。

### Navigation

桌面分组导航使用线性 SVG 与简短组名，位于品牌和连接状态之间；当前组以细定位线和字色强调。窄屏抽屉中保留组名、用途说明与当前组子页。组内页签与当前主导航使用森林绿选中线；键盘轮廓使用 `focus`。窄屏抽屉支持遮罩、Escape、焦点约束与回退，并屏蔽背景；未保存标记和离开守卫在侧栏、页签与浏览器历史导航中一致。

### InlineNotice / ObiStrip

InlineNotice 使用前导语义图标、完整边框和对应底色，信息图标与文字顶部对齐；错误为 `alert`，常规反馈为 `status`。持续反馈不会仅靠 Toast。

ObiStrip 用描述列表把标签和值分组，格间分隔线和语义底色说明范围、指标及风险，窄屏转双列。当前实现提示依赖完整边界与状态底色表达，不使用装饰性侧线。数值未知时显示未知，不伪装为零或满刻度。

### PlaybackStatus

点播状态面板以图标、阶段标题、解释与恢复动作串联检索、提交、服务端排队/转存及播放准备；没有假百分比。`ready` 表示入口读取检查通过，`preserved` 明确保留旧入口且未重验，`pollError` 独立说明状态读取失败并保留上次服务端状态。网页试播和 Jellyfin 入口只在服务端提供并达到可用状态后显示；网页试播仅使用同源 `/play`。

### ConfirmDialog / Reports / Gauges

原生 dialog 写明对象、范围或 ID、后果与具体动词；危险确认、冻结预检、CAS 冲突和显式恢复继续沿用原有安全语义。支持取消、Escape 和焦点回退。报告采用结构化描述列表，原始内容才用等宽；空间与健康率标尺仅展示真实采样和明确阈值。

## Do's and Don'ts

### Do:

- Do 复用共享按钮、表格、局部提示、结构化报告、标尺和确认框，使新页面沿用同一套状态语言。
- Do 在主操作附近保留范围、当前阶段、失败原因和下一步；冲突保留输入，预检显示冻结范围与有效性。
- Do 为浅深主题、键盘焦点、加载、空态、失败、只写凭据和窄屏逐一保留可理解的呈现。
- Do 用标准表单、真实表格与描述列表承载结构；长名称和标识允许换行。

### Don't:

- Don't 在片库、作品搜索、片源或包内文件列表请求海报；详情之外不扩展海报墙。
- Don't 把候选匹配、目录可见、preserved 或读取状态失败包装成已转存、已重验或转存失败，也不制造进度百分比。
- Don't 用旧的语义侧线替代当前完整边框或底色，也不把一个页面的局部值擅自加入共享 token。
- Don't 把管理令牌放入 URL、浏览器存储、DOM 属性、日志或报告；只写凭据不得回填。
