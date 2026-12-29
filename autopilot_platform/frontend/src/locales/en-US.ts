import type { MessageCatalog } from "./zh-CN";

/**
 * English UI message catalog matching the zh-CN key structure.
 */
export const enUSMessages: MessageCatalog = {
  // Network / Offline Banner
  "network.offlineBanner": "Network disconnected. Reconnecting automatically when back online.",
  "network.reconnected": "Network connection restored",

  // Shell & Chrome
  "shell.skipToMain": "Skip to main content",
  "shell.hydrating": "Restoring session…",
  "shell.navMenu": "Navigation menu",
  "shell.mainNav": "Main navigation",
  "shell.expandSidebar": "Expand sidebar",
  "shell.collapseSidebar": "Collapse sidebar",
  "shell.breadcrumb": "Breadcrumb",
  "shell.orgProjectContext": "Organization and project context",
  "shell.refresh": "Refresh",
  "shell.refreshCurrentPage": "Refresh current page",
  "shell.switchLocale": "Switch language",
  "shell.logout": "Sign out",
  "shell.closeError": "Dismiss error",

  // Common Actions
  "common.save": "Save",
  "common.cancel": "Cancel",
  "common.delete": "Delete",
  "common.refresh": "Refresh",
  "common.search": "Search",
  "common.export": "Export",
  "common.retry": "Retry",
  "common.loading": "Loading…",
  "common.empty": "No data",
  "common.confirm": "Confirm",

  // Navigation Sections & Items
  "nav.overview": "Overview",
  "nav.dashboard": "Dashboard",
  "nav.projects": "Projects",
  "nav.share": "Shared",
  "nav.design": "Test Design",
  "nav.designDashboard": "Design Overview",
  "nav.designDocs": "Requirements",
  "nav.designCases": "Intent Cases",
  "nav.designKnowledge": "Knowledge Base",
  "nav.exec": "Execution",
  "nav.artifacts": "Artifacts",
  "nav.appBuilds": "App Builds",
  "nav.jobs": "Jobs",
  "nav.schedules": "Schedules",
  "nav.reports": "Reports",
  "nav.infra": "Lab Resources",
  "nav.devices": "Devices",
  "nav.runners": "Runners",
  "nav.systemAdmin": "System Admin",
  "nav.orgAdmin": "Organization Admin",
  "nav.ops": "Operations",
  "nav.audit": "Audit",
  "nav.users": "Users",

  // Status Badges & Parameterized Copy
  "status.online": "Online",
  "status.offline": "Offline",
  "status.pending": "Pending",
  "status.running": "Running",
  "status.succeeded": "Succeeded",
  "status.failed": "Failed",
  "status.canceled": "Canceled",
  "status.flaky": "Flaky",
  "status.healthTitle": "Platform service health",
  "status.apiOk": "API Healthy",
  "status.serviceError": "Service Error",
  "status.checking": "Checking",
  "status.itemCount": "{count} items",
  "status.greeting": "Hello, {name}",

  // Error Boundary
  "errorBoundary.title": "Page Render Error",
  "errorBoundary.unknownError": "An unexpected rendering error occurred",
  "errorBoundary.retry": "Retry Render",
  "errorBoundary.reload": "Reload Page",
};
