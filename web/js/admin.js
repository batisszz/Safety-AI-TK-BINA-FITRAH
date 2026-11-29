/**
 * Menu Manajemen Akun (khusus admin).
 * Akun guru dari halaman login akan muncul di sini dengan status "Menunggu".
 */
(function () {
  "use strict";

  function apiBase() {
    return typeof getApiBaseUrl === "function" ? getApiBaseUrl() : window.location.origin;
  }

  const menuButton = document.getElementById("btn-manage-accounts");
  const modal = document.getElementById("modal-accounts");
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

  function setMessage(text, ok = false) {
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
      if (menuButton) menuButton.hidden = !isAdmin;
    } catch (e) {
      // Sesi belum siap; biarkan menu tersembunyi.
    }
  }

  function renderAccounts(items) {
    if (!Array.isArray(items) || items.length === 0) {
      tbody.innerHTML = '<tr><td colspan="5">Belum ada akun.</td></tr>';
      return;
    }
    tbody.innerHTML = items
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
    if (!isAdmin) return;
    tbody.innerHTML = '<tr><td colspan="5">Memuat akun...</td></tr>';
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

  function openAccountsModal() {
    if (!isAdmin) {
      setMessage("Hanya admin yang bisa mengelola akun.");
      return;
    }
    modal.classList.add("open");
    setMessage("");
    loadAccounts();
  }

  function closeAccountsModal() {
    modal.classList.remove("open");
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

  // Diekspos karena tombol di index.html memanggil fungsi lewat onclick.
  window.openAccountsModal = openAccountsModal;
  window.closeAccountsModal = closeAccountsModal;
  window.loadAccounts = loadAccounts;

  document.addEventListener("DOMContentLoaded", () => {
    refreshIdentity().then(() => {
      if (menuButton) {
        menuButton.addEventListener("click", openAccountsModal);
      }
    });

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
        setMessage("Akun berhasil dibuat dan langsung aktif.", true);
        loadAccounts();
      } catch (e) {
        setMessage("Gagal membuat akun.");
      } finally {
        button.disabled = false;
        button.textContent = "+ Tambah Akun";
      }
    });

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
  });
})();
