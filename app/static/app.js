/**
 * 初始化页面级轻交互。
 *
 * 当前版本除了保留工作台的视觉细节，还额外负责两类与 Playwright 浏览器联动的交互：
 * 1. 顶部 Instagram 登录按钮会请求后端聚焦 Playwright 登录页；
 * 2. 工作台内的“开始抓取”按钮会在必要时等待用户登录，再继续触发抓取任务。
 */
document.addEventListener("DOMContentLoaded", () => {
  setupHeroMotion();
  scrollSelectedPostIntoView();
  setupBrowserSessionActions();
  setupCrawlTrigger();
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
 * 绑定工作台中的开始抓取按钮。
 *
 * 后端会在必要时等待用户现场登录 Instagram，所以这里需要把按钮态和提示语管理好，
 * 避免用户误以为按钮失效。
 */
function setupCrawlTrigger() {
  const button = document.querySelector("[data-crawl-trigger]");
  const statusNode = document.querySelector("[data-crawl-status]");

  if (!button || !statusNode) {
    return;
  }

  button.addEventListener("click", async () => {
    const accountId = button.getAttribute("data-account-id");
    if (!accountId) {
      return;
    }

    const originalText = button.textContent;
    button.disabled = true;
    button.textContent = "等待登录或启动抓取…";
    statusNode.textContent = "如果 Playwright 浏览器里还没登录 Instagram，系统现在会切到登录页；登录完成后会自动继续抓取。";

    try {
      const response = await fetch(`/api/accounts/${accountId}/crawl`, { method: "POST" });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(payload?.detail || "抓取启动失败，请稍后重试。");
      }

      statusNode.textContent = payload.accepted
        ? "抓取任务已进入后台队列，页面稍后刷新后可看到最新进度。"
        : "该账号已经有抓取任务在执行，无需重复触发。";
      window.setTimeout(() => {
        window.location.reload();
      }, 1200);
    } catch (error) {
      statusNode.textContent = error instanceof Error ? error.message : "抓取启动失败，请稍后重试。";
      button.disabled = false;
      button.textContent = originalText;
    }
  });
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
