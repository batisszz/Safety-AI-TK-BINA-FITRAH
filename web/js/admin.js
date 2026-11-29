/**
 * Halaman Manajemen Akun (khusus admin).
 * Akun guru dari halaman login muncul di sini dengan status "Menunggu".
 */
(function () {
  "use strict";

  function apiBase() {
    return typeof getApiBaseUrl === "function" ? getApiBaseUrl() : window.location.origin;
  }

  const tbody = document.getElementById("accounts-tbody");
  const messageBox = document.getElementById("account-message");
  const form = document.getElementById("admin-account-form");
  let isAdmin = false;

  function apiFetch(path, options = {}) {
    return fetch(`${apiBase()}${path}`, {
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      ...options,
    });
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    })[ch]);
  }

  function setText(id, value) {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  function setMessage(text, ok = false) {
    if (!messageBox) return;
    messageBox.textContent = text || "";
    messageBox.style.color = ok ? "var(--status-safe)" : "var(--status-danger)";
  }

  async function errorMessage(response) {
    try {
      const body = await response.json();
      const detail = body.detail || body.error || {};
      if (typeof detail === "string") return detail;
      return detail.message || body.message || `HTTP ${response.status}`;
    } catch (e) {
      return `HTTP ${response.status}`;
    }
  }

  async function refreshIdentity() {
    try {
      const response = await apiFetch("/api/auth/me");
      if (!response.ok) return;
      const data = await response.json();
      isAdmin = Boolean(data.user && data.user.role === "admin");
    } catch (e) {
      // Sesi belum siap; biarkan aksi admin terkunci.
    }
  }

  function renderAccounts(items) {
    const list = Array.isArray(items) ? items : [];
    const active = list.filter((item) => Boolean(item.is_verified)).length;
    setText("account-total", String(list.length));
    setText("account-pending", String(list.length - active));
    setText("account-active", String(active));

    if (!tbody) return;
    if (list.length === 0) {
      tbody.innerHTML = '<tr><td colspan="5">Belum ada akun.</td></tr>';
      return;
    }
    tbody.innerHTML = list
      .map((item) => {
        const uid = escapeHtml(item.uid);
        const verified = Boolean(item.is_verified);
        const role = escapeHtml(item.role);
        const name = escapeHtml(item.name || item.email);
        const email = escapeHtml(item.email);
        const normalizedEmail = String(item.email || "").trim().toLowerCase();
        const protectedAdmin =
          normalizedEmail === "admin@safety.ai.local" ||
          normalizedEmail === "admin@safetyai.local";
        if (protectedAdmin) {
          return `<tr>
            <td>${name}</td>
            <td>${email}</td>
            <td>${role}</td>
            <td><span class="account-pill">Aktif · Utama</span></td>
            <td><span class="account-pill">Dilindungi</span></td>
          </tr>`;
        }
        const action = verified
          ? `<button class="btn-sm" type="button" data-action="unverify" data-uid="${uid}">Batalkan verifikasi</button>`
          : `<button class="btn-sm btn-success" type="button" data-action="verify" data-uid="${uid}">Verifikasi</button>`;
        return `<tr>
          <td>${name}</td>
          <td>${email}</td>
          <td>${role}</td>
          <td><span class="account-pill${verified ? "" : " pending"}">${verified ? "Aktif" : "Menunggu"}</span></td>
          <td>${action}<button class="btn-sm btn-danger" type="button" data-action="delete" data-uid="${uid}">Hapus</button></td>
        </tr>`;
      })
      .join("");
  }

  async function loadAccounts() {
    if (!isAdmin) {
      setMessage("Hanya admin yang bisa melihat daftar akun.");
      return;
    }
    if (tbody) tbody.innerHTML = '<tr><td colspan="5">Memuat akun...</td></tr>';
    try {
      const response = await apiFetch("/api/auth/accounts");
      if (!response.ok) {
        setMessage(await errorMessage(response));
        return;
      }
      const data = await response.json();
      renderAccounts(data.items);
    } catch (e) {
      setMessage("Tidak dapat memuat daftar akun.");
    }
  }

  async function setVerification(uid, verified) {
    try {
      const response = await apiFetch(
        `/api/auth/admin/accounts/${encodeURIComponent(uid)}/verification`,
        {
          method: "POST",
          body: JSON.stringify({ verified }),
        }
      );
      if (!response.ok) {
        setMessage(await errorMessage(response));
        return;
      }
      setMessage(verified ? "Akun telah diverifikasi." : "Verifikasi akun dibatalkan.", true);
      loadAccounts();
    } catch (e) {
      setMessage("Gagal mengubah verifikasi akun.");
    }
  }

  async function deleteAccount(uid) {
    if (!window.confirm("Hapus akun ini? Tindakan ini tidak bisa dibatalkan.")) return;
    try {
      const response = await apiFetch(`/api/auth/admin/accounts/${encodeURIComponent(uid)}`, {
        method: "DELETE",
      });
      if (!response.ok) {
        setMessage(await errorMessage(response));
        return;
      }
      setMessage("Akun dihapus.", true);
      loadAccounts();
    } catch (e) {
      setMessage("Gagal menghapus akun.");
    }
  }

  function openAccountsModal() {
    if (!isAdmin) {
      setMessage("Hanya admin yang dapat menambah akun.");
      return;
    }
    document.getElementById("modal-accounts")?.classList.add("open");
    document.getElementById("admin-name")?.focus();
  }

  function closeAccountsModal() {
    document.getElementById("modal-accounts")?.classList.remove("open");
    form?.reset();
  }

  // Dipakai tombol di halaman akun & modal.
  window.loadAccounts = loadAccounts;
  window.openAccountsModal = openAccountsModal;
  window.closeAccountsModal = closeAccountsModal;

  document.addEventListener("DOMContentLoaded", () => {
    document.addEventListener("safety:viewchange", (event) => {
      if (event.detail && event.detail.view === "accounts") loadAccounts();
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeAccountsModal();
    });

    refreshIdentity().then(() => {
      const accountsView = document.getElementById("view-accounts");
      if (accountsView && !accountsView.hidden) loadAccounts();
    });

    if (form) {
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        setMessage("");
        const payload = {
          name: document.getElementById("admin-name").value.trim(),
          email: document.getElementById("admin-email").value.trim(),
          password: document.getElementById("admin-password").value,
          role: document.getElementById("admin-role").value,
        };
        if (!payload.name || !payload.email || payload.password.length < 6) {
          setMessage("Lengkapi nama, email, dan kata sandi minimal 6 karakter.");
          return;
        }
        const button = document.getElementById("admin-create-btn");
        button.disabled = true;
        button.textContent = "Menyimpan...";
        try {
          const response = await apiFetch("/api/auth/admin/accounts", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          if (!response.ok) {
            setMessage(await errorMessage(response));
            return;
          }
          form.reset();
          closeAccountsModal();
          setMessage("Akun berhasil dibuat dan langsung aktif.", true);
          loadAccounts();
        } catch (e) {
          setMessage("Gagal membuat akun.");
        } finally {
          button.disabled = false;
          button.innerHTML = '<svg class="ic" aria-hidden="true"><use href="#i-users" /></svg> Simpan Akun';
        }
      });
    }

    if (tbody) {
      tbody.addEventListener("click", (event) => {
        const button = event.target.closest("button[data-action]");
        if (!button) return;
        const uid = button.getAttribute("data-uid");
        const action = button.getAttribute("data-action");
        if (!uid) return;
        if (action === "verify") setVerification(uid, true);
        else if (action === "unverify") setVerification(uid, false);
        else if (action === "delete") deleteAccount(uid);
      });
    }
  });
})();
