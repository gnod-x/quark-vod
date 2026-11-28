---
name: Quark VOD 影院典藏工作台
description: 围绕作品范围、冻结预检与执行结果的日常管理界面
colors:
  bg-canvas: "#f8f6f0"
  bg-surface: "#ffffff"
  bg-subtle: "#f1efe8"
  bg-field: "#ffffff"
  bg-rail: "#172636"
  rail-text: "#c7d3df"
  rail-active: "#243b53"
  rail-indicator: "#e86f5e"
  ink: "#1b2430"
  ink-muted: "#556270"
  ink-subtle: "#63717e"
  line: "#e2ded4"
  line-strong: "#c4beb1"
  accent: "#c44536"
  accent-hover: "#a53528"
  accent-soft: "#fcece9"
  accent-ink: "#ffffff"
  good: "#236b55"
  good-soft: "#e6f3ee"
  warn: "#8b5314"
  warn-soft: "#fdf3e1"
  danger: "#b52b37"
  danger-soft: "#fdecee"
  focus: "#a53528"
  dark-bg-canvas: "#0f161f"
  dark-bg-surface: "#16202c"
  dark-bg-subtle: "#1d2a38"
  dark-bg-field: "#121b26"
  dark-bg-rail: "#0b1119"
  dark-rail-text: "#b8c7d6"
  dark-rail-active: "#1d3145"
  dark-rail-indicator: "#ec7d6c"
  dark-ink: "#ecf1f6"
  dark-ink-muted: "#a7b5c4"
  dark-ink-subtle: "#94a4b5"
  dark-line: "#273545"
  dark-line-strong: "#3e5065"
  dark-accent: "#e86f5e"
  dark-accent-hover: "#f18778"
  dark-accent-soft: "#3a2324"
  dark-accent-ink: "#160d0c"
  dark-good: "#62c7a4"
  dark-good-soft: "#1b352d"
  dark-warn: "#eab562"
  dark-warn-soft: "#382c19"
  dark-danger: "#f2848d"
  dark-danger-soft: "#3b2024"
  dark-focus: "#f18778"
typography:
  headline:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "26px"
    fontWeight: 680
    lineHeight: 1.3
  title:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "18px"
    fontWeight: 650
    lineHeight: 1.4
  subtitle:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "15px"
    fontWeight: 650
    lineHeight: 1.5
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.6
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"PingFang SC\", \"Hiragino Sans GB\", \"Microsoft YaHei\", \"Segoe UI\", sans-serif"
    fontSize: "13px"
    fontWeight: 550
    lineHeight: 1.6
rounded:
  control: "6px"
  surface: "12px"
spacing:
  related: "8px"
  field: "16px"
  group: "24px"
  page: "32px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.accent-ink}"
    rounded: "{rounded.control}"
    padding: "9px 14px"
    height: "44px"
  button-primary-hover:
    backgroundColor: "{colors.accent-hover}"
  input:
    backgroundColor: "{colors.bg-field}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "10px 12px"
---
# Quark VOD 设计系统

## Overview

**Creative North Star:「独立影院典藏工作台」**

管理者在同一工作台完成查找作品、核对维护范围、提交预检和追踪任务。和纸暖白画布、深海靛青导航和柿朱红动作色承载精确而克制的界面；深色主题保留相同层级。

标准表单、原生确认框和带字段名的记录优先；影院海报是业务内容。系统中文字体由确认的 V2 方向指定，不下载外部字体。

## Colors

实际颜色来源为 web/src/styles/00-tokens.css。上方 tokens 记录已实现值；部分次要文字与警告色为可读性作过调整，以实现值为准。

柿朱红用于主要动作、选中与焦点；危险操作使用绯红描边、警告图标和具体对象确认。成功、警告与失败同时提供文字。

**The 真实状态 Rule.** 代码支持、依赖配置、当前开启与最近验证分别呈现；目录可见不表示设备和外部服务已验证。

## Typography

页面标题 26px、720px 以下 24px；二级标题 18px，三级 15px，正文 14px，说明和标签主要 13px，表头与数据辅助 12px。品牌副标和腰封标签有更小的局部字阶，不扩展为正文规范。

正文最大 72ch；数值使用 tabular-nums，标识与原始报告使用系统等宽栈。

## Layout

六层级联顺序为 tokens、base、shell、components、pages、responsive。桌面顶栏最小 80px，导航轨 224px，1180px 以下 204px；正文最大 1640px，左右留白 40px，紧凑桌面 24px。

900px 以下使用固定遮罩抽屉，不推挤正文；720px 以下单列、正文左右 16px、表格转带字段名的记录；380px 以下收敛顶栏与片库密度。基础节奏为 8px。

维护目录与详情并排时顶边一致；手机选中后在提交完成后滚至详情，保留列表和焦点。仅当前路由业务页挂载。

## Elevation & Depth

静态工作面依靠色阶与细边界区分。短暂 toast 使用 0 8px 24px #00000016 的柔和阴影；原生 dialog 和抽屉以遮罩隔离。内部段落使用标题、分隔与留白，不逐段嵌套卡片。

## Shapes

输入和按钮为 6px 圆角，主工作面与 dialog 为 12px，状态标签为 4px，表格与手机记录为 8px。控件最小交互宽高 44px，复选框与标签共同提供操作区域。

## Components

主动作实心柿朱红；普通动作使用工作面与边界；删除或治理使用描边危险样式。hover 可即时变色；连续动画仅 transform/opacity。按压 140ms、dialog 200ms、抽屉 240ms，reduced motion 去除位移缩放。

Obi 腰封以左语义边和分槽标签呈现作品、能力四维、预检与任务状态；手机为两列。精密标尺呈现空间 70/85 水位、源健康率与任务进度；未知保持未知。

响应表格保留稳定 tbody 标识及每格字段名。差异优先展示 NFO 前后字段、字幕逐行删除，JSON 只作展开回退。局部错误留在原处，toast 去重、可关闭且有界超时。

原生 dialog 展示具体操作、范围和影响，默认聚焦取消。抽屉约束焦点并屏蔽背景，原生 dialog 开启时优先处理键盘。未保存输入受点击、Back、Forward 与 beforeunload 守卫保护。

主题初始跟随系统，手动选择仅页面内存；管理令牌在模块闭包，退出和重载清会话。请求受 epoch、abort 与每键序号隔离。

## Do's and Don'ts

- 复用 Obi、Gauge、Table、Report、Notice 和原生 dialog。
- 范围、差异、到期与显式确认相邻；参数或范围变化作废预检。
- 保留真实加载、空态、失败和恢复动作，尊重减少动态和可见焦点。
- 不把哈希当片名或排序依据；不将未知结果显示为成功。
- 不把凭据写入 URL、持久存储、可见 DOM、日志或报告。
