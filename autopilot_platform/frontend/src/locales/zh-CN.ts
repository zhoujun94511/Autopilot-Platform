/**
 * Simplified Chinese (default) UI message catalog.
 * Keys cover core shell, navigation, status, error boundary, and offline banner copy.
 */
export const zhCNMessages = {
  // Network / Offline Banner
  "network.offlineBanner": "网络连接已断开，恢复后将自动重连",
  "network.reconnected": "网络已恢复连接",

  // Shell & Chrome
  "shell.skipToMain": "跳到主内容",
  "shell.hydrating": "正在恢复会话…",
  "shell.navMenu": "导航菜单",
  "shell.mainNav": "主导航",
  "shell.expandSidebar": "展开侧栏",
  "shell.collapseSidebar": "折叠侧栏",
  "shell.breadcrumb": "当前位置",
  "shell.orgProjectContext": "组织与项目上下文",
  "shell.refresh": "刷新",
  "shell.refreshCurrentPage": "刷新当前页数据",
  "shell.switchLocale": "切换语言",
  "shell.logout": "退出系统",
  "shell.closeError": "关闭错误提示",

  // Common Actions
  "common.save": "保存",
  "common.cancel": "取消",
  "common.delete": "删除",
  "common.refresh": "刷新",
  "common.search": "搜索",
  "common.export": "导出",
  "common.retry": "重试",
  "common.loading": "加载中…",
  "common.empty": "暂无数据",
  "common.confirm": "确认",

  // Navigation Sections & Items
  "nav.overview": "概览",
  "nav.dashboard": "总览",
  "nav.projects": "项目",
  "nav.share": "共享",
  "nav.design": "测试设计",
  "nav.designDashboard": "设计总览",
  "nav.designDocs": "需求文档",
  "nav.designCases": "意图用例",
  "nav.designKnowledge": "知识库",
  "nav.exec": "执行",
  "nav.artifacts": "工程制品",
  "nav.appBuilds": "应用资源",
  "nav.jobs": "批跑",
  "nav.schedules": "定时计划",
  "nav.reports": "报告",
  "nav.infra": "实验室资源",
  "nav.devices": "设备",
  "nav.runners": "执行器",
  "nav.systemAdmin": "系统管理",
  "nav.orgAdmin": "组织管理",
  "nav.ops": "运维",
  "nav.audit": "审计",
  "nav.users": "用户",

  // Status Badges & Parameterized Copy
  "status.online": "在线",
  "status.offline": "离线",
  "status.pending": "排队中",
  "status.running": "运行中",
  "status.succeeded": "已通过",
  "status.failed": "失败",
  "status.canceled": "已取消",
  "status.flaky": "不稳定",
  "status.healthTitle": "平台服务健康状态",
  "status.apiOk": "API 正常",
  "status.serviceError": "服务异常",
  "status.checking": "检测中",
  "status.itemCount": "共 {count} 项",
  "status.greeting": "你好，{name}",

  // Error Boundary
  "errorBoundary.title": "页面渲染异常",
  "errorBoundary.unknownError": "发生未知渲染错误",
  "errorBoundary.retry": "重试渲染",
  "errorBoundary.reload": "刷新页面",
} as const;

export type MessageKey = keyof typeof zhCNMessages;
export type MessageCatalog = Record<MessageKey, string>;
