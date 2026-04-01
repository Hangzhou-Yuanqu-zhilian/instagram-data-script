/**
 * 初始化页面级轻交互。
 *
 * 当前版本除了保留工作台视觉效果，还统一承接两类后台任务的实时状态：
 * 1. 抓取任务会通过 SSE 展示登录等待、帖子处理和完成摘要；
 * 2. 导出任务会展示目录准备、媒体导出和最终落盘路径。
 */
document.addEventListener("DOMContentLoaded", () => {
  setupHeroMotion();
  scrollSelectedPostIntoView();
  setupBrowserSessionActions();
  setupTaskTriggers();
  refreshBrowserSessionBanner();
});

/**
 * 为带媒体背景的工作台首屏补充轻量视差效果。
 *
 * 这样做的目的不是炫技，而是让大图背景在桌面端更有纵深，
 * 同时保持交互代码足够轻，不引入额外依赖。
 */
function setupHeroMotion() {
  const hero = document.querySelector(".workspace-hero--with-media");
  if (!hero) {
    return;
  }

  hero.addEventListener("pointermove", (event) => {
    const rect = hero.getBoundingClientRect();
    const offsetX = ((event.clientX - rect.left) / rect.width - 0.5) * 14;
    const offsetY = ((event.clientY - rect.top) / rect.height - 0.5) * 10;
    hero.style.backgroundPosition = `${50 + offsetX}% ${50 + offsetY}%`;
  });
}

/**
 * 让当前选中的帖子在详情页打开时自动停靠到可视区域。
 */
function scrollSelectedPostIntoView() {
  const selected = document.querySelector(".post-line.is-selected");
  if (selected) {
    selected.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}

/**
 * 绑定浏览器状态相关按钮。
 */
function setupBrowserSessionActions() {
  const openLoginButton = document.querySelector("[data-open-login]");
  if (!openLoginButton) {
    return;
  }

  openLoginButton.addEventListener("click", async () => {
    openLoginButton.disabled = true;
    try {
      await fetch("/api/browser-session/open-login", { method: "POST" });
      await refreshBrowserSessionBanner("Playwright 浏览器已切到 Instagram 登录页。");
    } finally {
      openLoginButton.disabled = false;
    }
  });
}

/**
 * 绑定抓取与导出按钮，并统一交给 SSE 任务面板管理状态。
 */
function setupTaskTriggers() {
  const triggers = Array.from(document.querySelectorAll("[data-task-trigger]"));
  const panel = createTaskPanelController();
  if (triggers.length === 0 || !panel) {
    return;
  }

  const originalLabels = new Map(triggers.map((button) => [button, button.textContent]));
  const originalDisabledStates = new Map(triggers.map((button) => [button, button.disabled]));
  let activeEventSource = null;
  let activeTaskState = { finished: true };

  function resetButtons() {
    for (const button of triggers) {
      button.disabled = Boolean(originalDisabledStates.get(button));
      button.textContent = originalLabels.get(button);
    }
  }

  function closeActiveStream() {
    if (activeEventSource) {
      activeEventSource.close();
      activeEventSource = null;
    }
  }

  async function createTask(button) {
    const accountId = button.getAttribute("data-account-id");
    const taskType = button.getAttribute("data-task-type");
    if (!accountId || !taskType) {
      return;
    }

    resetButtons();
    closeActiveStream();
    activeTaskState = { finished: false, type: taskType };

    for (const trigger of triggers) {
      trigger.disabled = true;
    }
    button.textContent = taskType === "crawl" ? "创建抓取任务…" : "创建导出任务…";
    panel.show(taskType === "crawl" ? "抓取任务" : "导出任务", taskType);
    panel.updateMessage("任务已提交，正在等待后端创建。");
    panel.updateMeta("即将连接实时事件流。");
    panel.updateProgress(2);

    try {
      const response = await fetch(`/api/accounts/${accountId}/${taskType}`, { method: "POST" });
      const payload = await response.json().catch(() => null);
      if (!response.ok || !payload?.task_id) {
        throw new Error(payload?.detail || "任务创建失败，请稍后重试。");
      }

      button.textContent = taskType === "crawl" ? "抓取任务运行中…" : "导出任务运行中…";
      panel.updateMessage("任务已创建，正在等待实时进度。");
      panel.updateMeta(`任务 ID：${payload.task_id}`);
      connectTaskStream(payload.task_id, taskType);
    } catch (error) {
      activeTaskState.finished = true;
      resetButtons();
      panel.markFailed(error instanceof Error ? error.message : "任务创建失败，请稍后重试。");
    }
  }

  function connectTaskStream(taskId, taskType) {
    const source = new EventSource(`/api/tasks/${taskId}/events`);
    activeEventSource = source;

    source.addEventListener("started", (event) => {
      const payload = parseTaskEvent(event);
      if (!payload) {
        return;
      }
      panel.show(payload.title || (taskType === "crawl" ? "抓取任务" : "导出任务"), taskType);
      panel.updateMessage(payload.message || "任务已开始。");
      panel.updateMeta(`任务 ID：${payload.task_id}`);
      panel.updateProgress(5);
    });

    source.addEventListener("stage", (event) => {
      const payload = parseTaskEvent(event);
      if (!payload) {
        return;
      }
      panel.updateMessage(payload.message || "任务阶段已更新。");
      panel.updateMeta(payload.stage ? `当前阶段：${payload.stage}` : "任务阶段已更新。");
    });

    source.addEventListener("progress", (event) => {
      const payload = parseTaskEvent(event);
      if (!payload) {
        return;
      }
      panel.updateMessage(payload.message || "任务正在执行。");
      panel.updateMeta(formatProgressMeta(payload));
      panel.updateProgress(calculatePercent(payload.current, payload.total));
    });

    source.addEventListener("item", (event) => {
      const payload = parseTaskEvent(event);
      if (!payload) {
        return;
      }
      panel.updateMessage(payload.message || "已处理一条子任务。");
      panel.updateMeta(formatItemMeta(payload));
    });

    source.addEventListener("completed", (event) => {
      const payload = parseTaskEvent(event);
      if (!payload) {
        return;
      }
      activeTaskState.finished = true;
      panel.markCompleted(payload.message || "任务已完成。", buildCompletionMeta(payload));
      resetButtons();
      closeActiveStream();
      refreshBrowserSessionBanner();
    });

    source.addEventListener("failed", (event) => {
      const payload = parseTaskEvent(event);
      if (!payload) {
        return;
      }
      activeTaskState.finished = true;
      panel.markFailed(payload.message || "任务失败，请稍后重试。", buildCompletionMeta(payload));
      resetButtons();
      closeActiveStream();
      refreshBrowserSessionBanner();
    });

    source.onerror = () => {
      if (activeTaskState.finished) {
        closeActiveStream();
        return;
      }
      panel.markWarning("实时连接已中断，可刷新页面查看最终状态。");
      resetButtons();
      closeActiveStream();
    };
  }

  for (const button of triggers) {
    button.addEventListener("click", () => {
      createTask(button);
    });
  }
}

/**
 * 组装任务面板控制器，避免事件回调直接操作零散 DOM。
 */
function createTaskPanelController() {
  const panel = document.querySelector("[data-task-panel]");
  if (!panel) {
    return null;
  }

  const title = panel.querySelector("[data-task-title]");
  const kind = panel.querySelector("[data-task-kind]");
  const message = panel.querySelector("[data-task-message]");
  const meta = panel.querySelector("[data-task-meta]");
  const bar = panel.querySelector("[data-task-progress-bar]");

  if (!title || !kind || !message || !meta || !bar) {
    return null;
  }

  return {
    show(taskTitle, taskType) {
      panel.hidden = false;
      panel.classList.remove("is-complete", "is-failed", "is-warning");
      title.textContent = taskTitle;
      kind.textContent = taskType === "crawl" ? "抓取" : "导出";
    },
    updateMessage(value) {
      message.textContent = value;
    },
    updateMeta(value) {
      meta.textContent = value;
    },
    updateProgress(percent) {
      bar.style.width = `${Math.max(0, Math.min(percent, 100))}%`;
    },
    markCompleted(value, metaValue) {
      panel.classList.add("is-complete");
      panel.classList.remove("is-failed", "is-warning");
      message.textContent = value;
      meta.textContent = metaValue || "任务已成功结束。";
      bar.style.width = "100%";
    },
    markFailed(value, metaValue) {
      panel.classList.add("is-failed");
      panel.classList.remove("is-complete", "is-warning");
      message.textContent = value;
      meta.textContent = metaValue || "任务已终止。";
    },
    markWarning(value) {
      panel.classList.add("is-warning");
      panel.classList.remove("is-complete", "is-failed");
      message.textContent = value;
    }
  };
}

/**
 * 把 SSE 事件体安全解析成对象。
 */
function parseTaskEvent(event) {
  try {
    return JSON.parse(event.data);
  } catch (_error) {
    return null;
  }
}

/**
 * 根据进度数字估算百分比。
 */
function calculatePercent(current, total) {
  const safeTotal = Number(total);
  const safeCurrent = Number(current);
  if (!safeTotal || Number.isNaN(safeTotal) || Number.isNaN(safeCurrent)) {
    return 12;
  }
  return Math.round((safeCurrent / safeTotal) * 100);
}

/**
 * 格式化数值化进度的说明文案。
 */
function formatProgressMeta(payload) {
  if (!payload.total) {
    return payload.message || "任务进行中。";
  }
  return `进度：${payload.current}/${payload.total} ${payload.unit || ""}`.trim();
}

/**
 * 格式化单项处理结果的说明文案。
 */
function formatItemMeta(payload) {
  const details = [];
  if (payload.shortcode) {
    details.push(`帖子 ${payload.shortcode}`);
  }
  if (payload.position !== undefined) {
    details.push(`媒体位 ${payload.position}`);
  }
  if (payload.status) {
    details.push(`状态 ${payload.status}`);
  }
  return details.join(" / ") || "子任务状态已更新。";
}

/**
 * 根据完成事件构建摘要文案。
 */
function buildCompletionMeta(payload) {
  if (payload.export_root) {
    return `导出目录：${payload.export_root}`;
  }

  const summary = payload.summary;
  if (summary && typeof summary === "object") {
    const parts = [];
    for (const [key, value] of Object.entries(summary)) {
      parts.push(`${key}: ${value}`);
    }
    if (parts.length > 0) {
      return parts.join(" / ");
    }
  }

  return payload.reason ? `原因：${payload.reason}` : "任务已结束。";
}

/**
 * 从后端拉取当前浏览器状态，并把首页横幅更新为更贴近实时的文案。
 */
async function refreshBrowserSessionBanner(overrideMessage) {
  const banner = document.querySelector("[data-browser-session-banner]");
  const textNode = document.querySelector("[data-browser-session-text]");
  if (!banner || !textNode) {
    return;
  }

  if (overrideMessage) {
    textNode.textContent = overrideMessage;
  }

  try {
    const response = await fetch("/api/browser-session");
    if (!response.ok) {
      return;
    }

    const payload = await response.json();
    if (payload.logged_in) {
      banner.classList.add("is-ready");
      textNode.textContent = "已登录 Instagram，可直接开始抓取。";
      return;
    }

    banner.classList.remove("is-ready");
    textNode.textContent = payload.browser_ready
      ? "浏览器已启动，但还没有登录 Instagram。"
      : `浏览器尚未就绪：${payload.startup_error || "等待初始化。"}`;
  } catch (_error) {
    // 浏览器状态只是一个增强提示，获取失败时不阻断页面主要功能。
  }
}
