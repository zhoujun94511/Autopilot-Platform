/**
 * DesignChat 会话分页列表（AUD-2026-12 Wave 1）。
 */
import { type ComputedRef, type Ref } from "vue";
import {
  CHAT_SESSION_PAGE_SIZE,
  listChatSessionsPage,
  type ChatSession,
} from "../api/designChat";
import { usePagedList } from "./usePagedList";

export function useDesignChatSessions(opts: {
  generalMode: ComputedRef<boolean>;
  filterProjectId: Ref<string | undefined> | Ref<string>;
  activeSessionId: Ref<string>;
  activeSession: Ref<ChatSession | null>;
}) {
  const { generalMode, filterProjectId, activeSessionId, activeSession } = opts;

  const sessionList = usePagedList<ChatSession>({
    immediate: false,
    pageSize: CHAT_SESSION_PAGE_SIZE,
    fetchPage: ({ page, pageSize }) => {
      if (generalMode.value) {
        return Promise.resolve({ items: [], total: 0, page: 1, page_size: pageSize });
      }
      return listChatSessionsPage(filterProjectId.value, { page, pageSize });
    },
    resetSources: [() => filterProjectId.value, generalMode],
  });

  const {
    items: sessions,
    total: sessionsTotal,
    page: sessionsPage,
    pageSize: sessionsPageSize,
    loading: sessionsLoading,
    hasLoaded: sessionsHasLoaded,
    reload: reloadSessions,
    setPage: setSessionsPage,
    setPageSize: setSessionsPageSize,
  } = sessionList;

  async function loadSessions(reset = true) {
    const prev = activeSession.value;
    await reloadSessions(reset);
    // 活动会话可能不在当前页（分页/刚创建）：不清空 activeSessionId，保留已有会话对象
    const found = sessions.value.find((s) => s.id === activeSessionId.value);
    if (found) {
      activeSession.value = found;
    } else if (activeSessionId.value && prev && prev.id === activeSessionId.value) {
      activeSession.value = prev;
    } else {
      activeSession.value = null;
    }
  }

  return {
    sessions,
    sessionsTotal,
    sessionsPage,
    sessionsPageSize,
    sessionsLoading,
    sessionsHasLoaded,
    setSessionsPage,
    setSessionsPageSize,
    loadSessions,
  };
}
