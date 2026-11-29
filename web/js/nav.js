/**
 * Navigasi halaman (Dashboard / Manajemen Akun) tanpa reload.
 * Sidebar berupa drawer yang dibuka dari tombol ikon di navbar kiri.
 */
(function () {
  "use strict";

  const VIEWS = new Set(["dashboard", "accounts"]);
  let canManageAccounts = false;

  function apiBase() {
    return typeof getApiBaseUrl === "function" ? getApiBaseUrl() : window.location.origin;
  }

  function notify(message) {
    if (typeof showToast === "function") showToast(message);
  }

  function viewFromHash() {
    const value = window.location.hash.replace(/^#/, "");
    return VIEWS.has(value) ? value : "dashboard";
  }

  function openSidebar() {
    document.getElementById("app-sidebar")?.classList.add("open");
    document.getElementById("sidebar-backdrop")?.classList.add("open");
    document.getElementById("btn-open-sidebar")?.setAttribute("aria-expanded", "true");
    document.getElementById("app-sidebar")?.setAttribute("aria-hidden", "false");
    document.querySelector(".side-nav:not([hidden])")?.focus();
  }

  function closeSidebar() {
    document.getElementById("app-sidebar")?.classList.remove("open");
    document.getElementById("sidebar-backdrop")?.classList.remove("open");
    document.getElementById("btn-open-sidebar")?.setAttribute("aria-expanded", "false");
    document.getElementById("app-sidebar")?.setAttribute("aria-hidden", "true");
  }

  function setView(view, updateHash = true) {
    const target = VIEWS.has(view) ? view : "dashboard";

    document.querySelectorAll(".view").forEach((el) => {
      el.hidden = el.id !== `view-${target}`;
    });

    document.querySelectorAll(".side-nav").forEach((btn) => {
      const active = btn.dataset.view === target;
      btn.classList.toggle("active", active);
      if (active) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });

    if (updateHash && window.location.hash !== `#${target}`) {
      window.location.hash = target;
    }

    document.dispatchEvent(new CustomEvent("safety:viewchange", { detail: { view: target } }));
  }

  async function refreshAccess() {
    try {
      const res = await fetch(`${apiBase()}/api/auth/me`, { credentials: "include" });
      if (res.ok) {
        const data = await res.json();
        canManageAccounts = Boolean(data.user && data.user.role === "admin");
      }
    } catch (e) {
      // Sesi belum siap; menu akun tetap tersembunyi.
    }

    const accountNav = document.getElementById("nav-accounts");
    if (accountNav) accountNav.hidden = !canManageAccounts;

    if (!canManageAccounts && viewFromHash() === "accounts") {
      setView("dashboard");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("btn-open-sidebar")?.addEventListener("click", openSidebar);
    document.getElementById("btn-close-sidebar")?.addEventListener("click", closeSidebar);
    document.getElementById("sidebar-backdrop")?.addEventListener("click", closeSidebar);

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeSidebar();
    });

    document.querySelectorAll("[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.view;
        if (target === "accounts" && !canManageAccounts) {
          notify("Hanya admin yang dapat membuka Manajemen Akun.");
          return;
        }
        setView(target);
        closeSidebar();
      });
    });

    window.addEventListener("hashchange", () => {
      const target = viewFromHash();
      if (target === "accounts" && !canManageAccounts) {
        setView("dashboard");
        return;
      }
      setView(target, false);
    });

    setView(viewFromHash(), false);
    refreshAccess();
  });
})();
