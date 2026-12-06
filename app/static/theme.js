// 外觀：跟隨系統／淺色／深色。選擇存在 localStorage，套到 <html data-theme="light|dark"> 與 color-scheme；
// 變更時發 window 的 themechange 事件（detail.dark），地圖等用 JS 上色的元件自己重畫。
// 放在 <head> 同步載入，避免先閃一下另一個配色。頁面上 .theme-btn 按鈕點開選單選擇。
(() => {
  const KEY = "theme";
  const MODES = ["auto", "light", "dark"];
  const LABEL = { auto: "跟隨系統", light: "淺色", dark: "深色" };
  const ICON = {
    auto: '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor"/>',
    light: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    dark: '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
  };
  const mq = matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;
  let mode = "auto";
  try {
    const saved = localStorage.getItem(KEY);
    if (MODES.includes(saved)) mode = saved;
  } catch { /* 隱私模式等無法存取 localStorage：照系統 */ }

  const isDark = () => mode === "dark" || (mode === "auto" && mq.matches);

  // 按鈕固定顯示「目前模式的圖示＋外觀」，點開選單直接選（不再點一下輪流切換，避免看不懂）
  function render(btn) {
    btn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON[mode]}</svg><span>外觀</span>`;
    btn.title = `外觀：${LABEL[mode]}`;
    btn.setAttribute("aria-haspopup", "menu");
    if (menu) {
      for (const it of menu.querySelectorAll("[data-mode]")) it.setAttribute("aria-checked", String(it.dataset.mode === mode));
    }
  }

  // 選單：原生 popover（點外面或按 Esc 自動關閉），開啟時對齊按鈕右下
  let menu = null, opener = null;
  function buildMenu() {
    menu = document.createElement("div");
    menu.id = "themeMenu";
    menu.className = "theme-menu";
    menu.setAttribute("popover", "");
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", "外觀");
    menu.innerHTML = MODES.map(m => `<button type="button" role="menuitemradio" data-mode="${m}">
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON[m]}</svg><span>${LABEL[m]}</span>
      <svg class="tm-check" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg></button>`).join("");
    menu.addEventListener("click", e => {
      const it = e.target.closest("[data-mode]");
      if (!it) return;
      set(it.dataset.mode);
      menu.hidePopover();
      opener?.focus();
    });
    menu.addEventListener("keydown", e => {
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      e.preventDefault();
      const items = [...menu.querySelectorAll("[data-mode]")];
      const i = items.indexOf(document.activeElement);
      items[(i + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length].focus();
    });
    document.body.append(menu);
  }
  function openMenu(btn) {
    if (!menu.showPopover) { set(MODES[(MODES.indexOf(mode) + 1) % MODES.length]); return; }  // 太舊的瀏覽器：退回輪流切換
    if (menu.matches(":popover-open") && opener === btn) { menu.hidePopover(); return; }
    opener = btn;
    menu.showPopover();
    const r = btn.getBoundingClientRect(), w = menu.offsetWidth;
    menu.style.top = `${r.bottom + 6}px`;
    menu.style.left = `${Math.max(8, Math.min(r.right - w, innerWidth - w - 8))}px`;
    menu.querySelector(`[data-mode="${mode}"]`).focus();
  }

  function apply(notify) {
    const dark = isDark();
    root.dataset.theme = dark ? "dark" : "light";
    root.style.colorScheme = dark ? "dark" : "light";
    for (const m of document.querySelectorAll('meta[name="theme-color"]')) {
      m.removeAttribute("media");
      m.content = dark ? "#0f172a" : "#f5f7fa";
    }
    document.querySelectorAll(".theme-btn").forEach(render);
    if (notify) dispatchEvent(new CustomEvent("themechange", { detail: { dark } }));
  }

  function set(m) {
    const was = isDark();
    mode = MODES.includes(m) ? m : "auto";
    try { mode === "auto" ? localStorage.removeItem(KEY) : localStorage.setItem(KEY, mode); } catch { /* 存不了就只套這一頁 */ }
    apply(isDark() !== was);
  }

  mq.addEventListener?.("change", () => { if (mode === "auto") apply(true); });
  apply(false);
  document.addEventListener("DOMContentLoaded", () => {
    apply(false);  // <head> 執行時 meta 與按鈕可能還沒解析
    buildMenu();
    apply(false);
    for (const btn of document.querySelectorAll(".theme-btn")) {
      btn.addEventListener("click", () => openMenu(btn));
    }
  });
  window.siteTheme = { isDark, set, mode: () => mode };
})();
