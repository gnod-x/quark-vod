# 夸克点播 UI 样式与交互审计

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

审计日期：2026-12-22，Asia/Shanghai。性质：源码分析与隔离浏览器复现，未修复应用。

## 结论与范围

当前界面有统一的午夜蓝、暖金、海报与分隔列表基础，但几处通用覆盖规则破坏了组件边界。已确认 **10 项问题：P1 4 项、P2 6 项，无 P0**。优先处理吸顶叠字、浅色主题选中态对比度、搜索错误被弹窗遮住和手机图标按钮无名称，再处理容器布局、触控尺寸和导航状态。

本轮基线为 `dev` 的 `087243624a1de55500119b6a2cfce580281ef6de`；开始审计时工作区干净。分析对象是当前 `apps/admin/src/`，不是上一轮 `0b29c65`，也不是旧兼容 checkout。

本轮实际执行：

- 阅读壳层、公共组件、主题 token、九份样式文件、影院呈现/状态与管理页面源码，并核对 `PRODUCT.md`、`DESIGN.md` 和相关交互契约。
- 使用仓库合成 HTTP fixture 与当前打包资源，在 Chromium 中采集 **320 / 390 / 768 / 1024 / 1440px × 双主题 × 16 种页面状态，共 160 个状态**。其中包含影院五种视图及十一个管理页面；这是布局观测矩阵，不是 160 项完整业务验收。
- 针对搜索失败、透明吸顶、浅色选中态、桌面功能面板焦点、手机可访问名称、包内弹窗和搜索结果网格另作复现。浏览器断网，只允许容器内部合成 HTTP 与本地海报 fixture，不挂载生产数据。
- 160 个状态的页面根节点没有横向溢出；基础 fixture 错误清单为空。组件内部裁切、信息叠加和错误反馈仍存在，不能用根节点无溢出替代组件验收。
- `impeccable detect apps/admin/src --json` 返回空数组；这次静态扫描没有检出下列问题，不能用它代替 CSS 计算值和浏览器检查。
- 当前 manifest 的十个资源文件名摘要校验通过；`apps/admin/scripts/build.mjs --check` 逐字节核对通过。因此本次浏览器现象可以与当前源码对应。补充构建检查使用现有工具附带的 Node `v26.14.0`，未重新执行契约中的 Node 22 全套门禁。

未执行全量 Python/Vitest、完整历史 UI 验收、WebKit、实体手机/屏幕阅读器、真实照片清晰度评测、生产入口重新验收、真实云端读写或播放。初次诊断脚本的等待条件曾因 CSP 和错误文案标准化失败，改正探针后专项完成；这些脚本错误没有记为应用缺陷。

## 审计评分

评分用于本次排优先级，不是 WCAG 认证或性能跑分。

| 维度 | 分数 / 4 | 依据 |
| --- | --- | --- |
| 可访问性 | 2 | 已有原生 dialog、焦点样式和语义状态，但手机管理按钮无名称、选中数字对比度不足、桌面遮罩面板漏焦点 |
| 性能 | 3 | 海报 lazy/async、按组加载；本项主要依据实现，没有采集帧率或 Web Vitals |
| 主题 | 2 | token 齐全，部分状态仍错用前景/背景配对，Hero 状态覆盖浅色顶栏 |
| 响应式 | 2 | 根节点无溢出，但弹窗按视口排五列、部分手机触控目标退回 36px |
| 实现一致性 | 2 | 通用选择器影响弹窗和吸顶栏，组件隔离不足 |
| **总计** | **11 / 20** | **需要实质修正；现有视觉基础可保留** |

实现一致性判断：**未通过**。证据是 UI-01、UI-05、UI-06、UI-07、UI-09 的实际生效值和截图；不是因为文件多或静态检测器给了某个分数。

## 问题总表

| 编号 | 级别 | 问题 | 主要影响 |
| --- | --- | --- | --- |
| UI-01 | P1 | 吸顶导航变透明，正文从文字后面穿过 | 配置页滚动叠字；任务/待上架页同类规则受影响 |
| UI-02 | P1 | 浅色主题部分选中态使用深字配深金底 | 集数、转存筛选和部分步骤难读 |
| UI-03 | P1 | 搜索失败提示在模态弹窗背后 | 用户看不到失败原因，弹窗仍显示普通引导 |
| UI-04 | P1 | 手机顶栏管理按钮没有可访问名称 | 屏幕阅读器只读出“按钮” |
| UI-05 | P2 | 已进入详情，壳层仍认为在首页 Hero 上 | 浅色顶栏白字压在浅底上，导航风格错误 |
| UI-06 | P2 | 网盘包内检查弹窗被通用规则撑满桌面 | 1440px 视口下弹窗宽 1430px，偏离公共弹窗尺度 |
| UI-07 | P2 | 搜索结果按浏览器宽度排五列 | 560px 弹窗内海报仅约 88px，文字封面被裁切 |
| UI-08 | P2 | 新规则覆盖了手机 44px 最小目标 | 分类与转存快捷筛选实际高 36px |
| UI-09 | P2 | 筛选栏被改成 static | 长列表滚动后失去搜索/筛选入口 |
| UI-10 | P2 | 桌面功能面板遮罩与键盘行为不一致 | Tab 进入背后页面，菜单按钮关联错误区域 |

## P1：优先修正

### UI-01：吸顶导航透明，滚动发生叠字

类别：布局、实现一致性。

位置：

- 06-interactions.css:487（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/06-interactions.css:487`） 原先给 `.configuration-jumps` 设置 sticky 和画布背景。
- 04-pages.css:1597（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/04-pages.css:1597`） 对任务/待上架页签设置 sticky 和实心背景。
- 07-plan-a.css:776（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:776`） 将这些控件合并覆盖为 `background: transparent`、`padding: 0`。

复现：390px 打开配置页，向下滚动 570px。顶部导航吸附在 `y=58px`，高度为 `93px`，计算背景为全透明；基础配置说明从 `y≈35px` 延伸进导航区域，和导航文字实际重叠。任务中心、待上架页签的计算背景也为透明，具有同类风险；本轮直接叠字截图来自配置页。

影响：导航和正文同时可见，阅读、定位和触控判断都变差。这里需要修正的是吸顶区域遮挡关系，不能用减小字号掩盖。

建议：为吸顶状态保留随主题变化的实心底，或有足够不透明度的表面；将页签外观与 sticky 容器背景分开。分别检查正常滚动、短横屏及放大字体。

证据：390px 配置页叠字（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/390-configuration-scroll.png`）。

### UI-02：浅色主题的强调前景和填充背景没有配对

类别：主题、可访问性；小字适用 WCAG 1.4.3 的 4.5:1 门槛。

位置：

- 00-tokens.css:87（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/00-tokens.css:87`）：浅色 `--accent=#8e5e19`、`--accent-action=#f0c97e`、`--accent-ink=#1d2230`。
- cinema-media.css:469（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/cinema-media.css:469`）：选中集数仍使用 `--accent` 背景与 `--accent-ink` 文字。
- 04-pages.css:1350（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/04-pages.css:1350`）：转存快捷筛选同样配对。
- cinema-media.css:616（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/cinema-media.css:616`）：当前点播步骤也使用同一组颜色。

复现：切浅色主题，打开作品详情或转存任务页。浏览器实际选中集数和“全部”筛选都是 `rgb(29,34,48)` 文字、`rgb(142,94,25)` 背景；对比度只有 **2.84:1**。正常主按钮使用浅金 `--accent-action` 后，同样深字的对比度约 **10.09:1**。

相邻问题：全局 `::selection` 也复用同一错误配对，见 01-base.css:232（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/01-base.css:232`）。浅色 placeholder 的 `#64748b` 配字段底 `#f1f4f8` 约 **4.31:1**，也略低于约定值；该项是 token 数学核对，没有逐个输入框截图。

建议：区分“作为文本的强调色”和“作为实心背景的动作色”，所有实心选中态成对使用前景/背景 token；调整 placeholder 前景。把集数、步骤、筛选、文字选择一并验收，不能只修主按钮。

证据：浅色详情（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/1024-light-detail.png`），`focused.json` 中的 `light-contrast`。

### UI-03：搜索失败提示被自己的模态弹窗挡住

类别：交互反馈、实现一致性。

位置：

- CinemaPage.tsx:495（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/pages/cinema/CinemaPage.tsx:495`）：`#cinemaMessage` 渲染在页面主面。
- CinemaPage.tsx:656（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/pages/cinema/CinemaPage.tsx:656`）：搜索已经放入 `#cinemaSearchSheet` 原生模态弹窗。
- useCinema.ts:267（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/pages/cinema/useCinema.ts:267`）：搜索 catch 只更新外面的 `notice`。
- CinemaPage.tsx:740（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/pages/cinema/CinemaPage.tsx:740`）：失败时弹窗仍走站内匹配/普通引导分支。

复现：390px、1440px 各打开搜索，合成 search 返回 503。页面外的消息已经变成“后端或依赖服务暂未就绪……”，但 `#cinemaSearchSheet` 中没有该消息，仍显示“输入片名按回车搜索全库……”。弹窗保持 `:modal`，外层提示处于遮罩后。

影响：点击看似没有结果，用户无法区分接口失败和没有匹配作品。搜索异常时外层提示还可能影响首页 Hero 的流式位置，进一步说明消息归属不正确。

建议：让搜索弹窗内部持有并展示当前请求的 loading/error/empty 状态，保留输入及重试入口。作品搜索、AI 扩搜、网盘直搜分别核对错误归属；本轮直接复现的是作品搜索失败。

证据：手机搜索失败（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/390-error-search.png`）、桌面搜索失败（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/1440-error-search.png`）。

### UI-04：手机顶栏“管理”图标没有可访问名称

类别：可访问性；WCAG 4.1.2。

位置：Shell.tsx:341（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/components/Shell.tsx:341`） 的按钮没有 `aria-label`；02-shell.css:734（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/02-shell.css:734`） 在窄屏隐藏 `.topbar-tool span`，图标本身又是装饰 SVG。

复现：390px 的 `.admin-tool` 可访问快照是 `- button`；1440px 同一按钮是 `- button "管理"`。这不是仅凭源码推测。

影响：使用屏幕阅读器时无法识别该按钮用途。其他搜索和菜单按钮已经有显式名称，可沿用。

建议：为该按钮增加稳定名称，隐藏视觉文案不能同时删掉辅助技术名称；保留真实待处理数量的附加描述。

## P2：布局与操作一致性

### UI-05：详情页继承了首页 Hero 顶栏状态

位置：Shell.tsx:301（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/components/Shell.tsx:301`）、CinemaPage.tsx:510（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/pages/cinema/CinemaPage.tsx:510`）、02-shell.css:37（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/02-shell.css:37`）。

`heroMode` 只判断已登录、影院路由、`cinemaSection==='today'`。实际 Hero 还要求 `!work`；打开作品详情没有切换 section，因此壳层继续附加 `over-hero`。

复现：浅色首页点击作品，保持页面顶部。Hero 已卸载，但顶栏仍是深色到透明渐变和白字。1024px 截图显示导航白字压在浅色画布/浅灰渐变上；深色主题不如浅色明显。

建议：顶栏装饰状态由实际 Hero 可见性驱动，浏览和详情状态使用同一个可靠来源；检查返回首页和滚动阈值。

证据：1024px 浅色详情顶栏（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/1024-light-detail.png`）。

### UI-06：包内检查弹窗被页面直接子元素规则撑满

位置：07-plan-a.css:10（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:10`）、CinemaPage.tsx:1067（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/pages/cinema/CinemaPage.tsx:1067`）、06-interactions.css:148（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/06-interactions.css:148`）。

`.cinema-page > :not(.cinema-hero):not(.search-sheet-dialog)` 给所有其他直接子元素设置 `width:100%`、`max-width:none`、页面左右 padding。`#cinemaRawFiles` 恰好是直接子元素，公共 `.cinema-dialog` 的 760px 宽度被覆盖。

复现：1440px → 搜索 → 直搜网盘 → 查包内。弹窗实际宽 **1430px**，左右各带约 **57.6px** 页面 padding；手机也叠加一层页面内边距。结果是同一种业务弹窗在不同入口尺度不一致、正文过长。

建议：页面留白只作用于明确的页面区块；排除 `dialog`/浮层等组件。继续保留手机底部抽屉设计，本轮没有把手机全宽本身列为缺陷。

证据：桌面包内弹窗（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/1440-raw-dialog.png`）、手机包内弹窗（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/390-raw-dialog.png`）。

### UI-07：搜索结果网格没有按容器宽度适配

位置：07-plan-a.css:484（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:484`）、07-plan-a.css:397（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:397`）、CinemaPage.tsx:739（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/pages/cinema/CinemaPage.tsx:739`）、cinema-media.css:238（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/cinema-media.css:238`）。

搜索弹窗宽度上限为 560px，却复用基于浏览器视口断点的五列网格。文字封面继续使用桌面 64px 首字、上下 padding 与两行片名，没有按弹窗内的卡片尺寸缩放。

复现：1440px 打开搜索并返回十二个合成片目。弹窗 560px、内容区 514px、五列各约 **88.4px**，海报高约 **132.6px**；文字封面片名底部超出自身约 **19.1px**，被 `overflow:hidden` 裁掉，部分又被“已保存”徽标盖住。截图中可见半截文字。

建议：为弹窗结果使用独立的最小卡片宽度/容器查询；文字封面根据实际卡片尺寸排版，并预留徽标区域。桌面整页保持原海报密度，不应为了弹窗全局改成两列。

证据：搜索结果裁切（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/1440-light-search-results.png`），`extra.json` 的 `search-grid`。

### UI-08：手机触控尺寸被末尾规则改回 36px

位置：05-responsive.css:260（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/05-responsive.css:260`）、07-plan-a.css:1010（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:1010`）、07-plan-a.css:1139（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:1139`）。

公共响应式层先保证 44px；同一层后面的、更具体的规则又把手机分类按钮和转存状态按钮改为 36px。

复现：390px、320px 的“全部 / 电影 / 剧集 / 综艺”四个按钮和转存“全部 / 失败 / 保存中 / 已保存 / 已清理”实际高度均为 **36px**。768px 触屏场景的菜单按钮宽度还只有 **40px**。

影响：高频操作点击区域变小，和同屏 44px 表单、底部导航不一致。这违反项目的 44px 触屏约定；不能把所有小于 44px 的目标都直接宣称为 WCAG 2.5.8 失败，后者还有 24px 及间距例外条件。

建议：将 36px 仅限定于精细指针桌面，触屏/窄屏规则最后统一兜底。排除折叠内容和动画中间帧后再检查真实点击区域。

证据：390px 分类（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/390-light-library.png`）、转存筛选（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest/390-dark-transfers.png`），`measurements.json`。

### UI-09：原本吸顶的列表筛选被改为普通流

位置：06-interactions.css:2（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/06-interactions.css:2`）、07-plan-a.css:313（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:313`）、07-plan-a.css:889（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:889`）、07-plan-a.css:913（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/styles/07-plan-a.css:913`）。

`.cinema-browse-controls`、管理页 `.transfer-toolbar`、作品搜索条被改为 `position:static`。这不是 CSS layer 名叫 responsive 就只在手机生效；无 media 包裹的覆盖会影响桌面。

复现：390px 和桌面布局的片库筛选、转存筛选计算值均为 `static`，滚动后随正文离开。原交互契约要求长列表筛选常驻、短横屏才解除吸顶。

建议：保留原 sticky 与滚动偏移策略，只调整表面、边框与间距；高度不足 500px 时继续使用原例外。与 UI-01 一起验证，恢复 sticky 后必须同时有正确背景。

### UI-10：桌面全部功能面板漏焦点，菜单关联对象错误

位置：Shell.tsx:175（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/components/Shell.tsx:175`）、Shell.tsx:364（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/components/Shell.tsx:364`）、Shell.tsx:376（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/components/Shell.tsx:376`）。

桌面 launcher 使用普通 div 的 `role="dialog"` 和全屏遮罩，只处理 Escape、初始焦点，没有手机抽屉已有的背景 inert 与 Tab 约束；触发器始终 `aria-controls="workspaceRail"`，桌面实际打开的是 `launcherPanel`。

复现：1440px 打开全部功能，持续 Tab。第 **20** 次进入遮罩后面的 `#tab-transfers`，面板仍开着。该数字依赖当前面板控件数，验收应断言焦点归属而不是硬编码次数。

影响：鼠标被遮罩阻隔，键盘却可操作背后的页面；界面呈现与交互模型不一致。

建议：用原生模态 dialog 或复用现有抽屉的焦点/inert 协议，按实际打开对象设置 `aria-controls`，统一 Escape、关闭和回焦行为。不能只加 `aria-modal` 而不实现相应行为。

## 尚不作为缺陷计数的设计与维护问题

1. **首页背景素材用途不匹配。** CinemaPage.tsx:464（仓库外：`/home/dong/projects/quark-vod-workbench/web/src/pages/cinema/CinemaPage.tsx:464`） 直接把 `poster` 铺成宽屏 Hero；后端常见输出是 catalog.py:185（仓库外：`/home/dong/projects/quark-vod-workbench/app/quark_vod/integrations/hometheater/cinema/catalog.py:185`） 的 `w500` 竖海报。合成样本自然尺寸 500×750，被 `cover` 显示到约 1487×659 的变换后区域。对常见 2:3 海报，宽屏下会大幅裁掉上下内容；位图还存在放大变糊的风险。建议有条件时提供符合用途的 backdrop，缺图时使用现有氛围底。合成 SVG 不能证明真实照片模糊程度，因此这里没有把“线上已经糊了”写成实测结论。
2. **实现与设计契约已经漂移。** 源码侧栏 190px、顶栏 76px、桌面指标数字 30px；文档仍包含 236px、54px、24px 等另一组约定。部分变化可能是有意设计，需要用户判断，不能仅因不同就定 bug。它会让以后修改和验收选错参照，确定视觉方向后应统一来源。
3. **样式覆盖债务明显。** 九份 CSS 合计 8649 行；本轮统计按文件拼接另含分隔换行时为 8657 行，源码字节约 178KB，打包 CSS 约 129KB。规模本身不证明慢；实际问题是同一组件在多个文件、多个 layer 反复定义，而且 `.section`、`.page-heading`、`.subtabs`、页面直接子元素等选择器横跨不同用途。UI-01/06/07/08/09 是它已经造成的具体后果，不应继续靠新增整页覆盖文件解决。

## 已排除的误报与保留的优点

- 追更的“在看作品 / 一周安排”页签在当前桌面版本可见，本轮没有复现被隐藏。
- 危险按钮没有变成金色悬停；节点移除按钮实测仍是红色文字与红色背景，末尾已有专门规则，不列问题。
- Hero 背景图 `scale(1.04)` 会越出自己的几何矩形，但祖先正确裁切，没有造成页面横向滚动，不能据这个矩形判为溢出。
- 已检查手机页面底部的活动条与最后一张海报，所测合成场景没有遮住末项；不宣称所有任务/键盘场景都已覆盖。
- 稳定的深浅主题 token、原生业务弹窗、图片来源限制、失败文字封面、lazy/async 图片、内存令牌和分组加载都值得保留。此次缺陷主要集中在覆盖边界、状态和容器响应式，不需要据此推翻整套视觉。

## 建议的修复顺序与验收

1. P1：`$impeccable harden` / `$impeccable colorize`。先修 UI-01/02/03/04，分别用滚动叠字截图、对比度、503 搜索错误和手机可访问快照验收。
2. P2：`$impeccable adapt` / `$impeccable layout`。修 UI-05/06/07/08/09，以实际 Hero 状态、弹窗容器宽度、封面子元素边界、触控尺寸和滚动后位置验收。
3. P2：`$impeccable harden`。修 UI-10，验证面板内 Tab/Shift+Tab、Escape、回焦、背景不可操作及正确控件关联。
4. `$impeccable audit`。重新检查 320–1440px、浅深主题、窄高/短横屏、长标题和文字放大，保留关键截图。维护已有业务请求、危险确认、dirty/CAS 和 generation 隔离。
5. `$impeccable polish`。功能与布局边界稳定后再统一字号、留白、阴影和封面细节。

正式修复时至少补查：任务/待上架长列表吸顶、真实空/失败/已有结果后失败的搜索、不同弹窗嵌套、触屏与精细指针、reduced-motion、反代前缀。当前报告只完成分析，不表示上述修复或复验已经执行。

## 证据位置与复核方式

固定证据目录：/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/ui-style-audit-latest`）。这是本次开发仓库的独立 UI 诊断材料，不替代现役发行/部署验收。

- `probe.py` / `measurements.json`：160 个布局状态及计算值。
- `focused.py` / `focused.json`：错误反馈、吸顶叠字、主题颜色、可访问名称、焦点与包内弹窗专项。
- `extra.py` / `extra.json`：搜索结果裁切、危险按钮反证与 Hero 素材尺寸。
- `build-check.log`：本轮补充确定性资源核对；`detector.json` 为静态扫描空结果。
- `SHA256.json`：二十份原始证据、本报告副本和归档说明的逐文件摘要；不包含摘要文件自身。

探针依赖仓库 tests 下的合成 fixture、Python Playwright/Pillow 和与版本匹配的浏览器；通过 `PYTHONPATH=<依赖>:/repo/app:/repo/tests` 在断网容器中运行，源码只读挂载到 `/repo`，独立输出目录挂载到 `/lab`。不要把这些探针指向生产服务或套入真实凭据。

本轮仅新增此分析文档和本地诊断材料，没有修改应用、提交、推送或部署。
