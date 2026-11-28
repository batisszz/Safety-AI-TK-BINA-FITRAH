/**
 * Halaman login dashboard Safety AI.
 * Memakai kredensial SIA yang sama dengan sistem informasi sekolah (shared auth).
 */
(function () {
  "use strict";

  const form = document.getElementById("login-form");
  const errorBox = document.getElementById("login-error");
  const submitButton = document.getElementById("login-submit");
  const passwordInput = document.getElementById("login-password");
  const toggleButton = document.getElementById("login-toggle-password");

  function safeNext() {
    const value = new URLSearchParams(window.location.search).get("next") || "/";
    // Hanya izinkan path lokal agar tidak menjadi open redirect.
    return value.startsWith("/") && !value.startsWith("//") ? value : "/";
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.classList.add("show");
  }

  function clearError() {
    errorBox.textContent = "";
    errorBox.classList.remove("show");
  }

  async function apiFetch(path, options) {
    return fetch(path, {
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      ...options,
    });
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

  // Jika pengguna sudah login di SIA (cookie tkbf_token), /api/auth/me akan
  // menukarnya menjadi sesi dashboard secara otomatis (SSO-like).
  async function tryExistingSession() {
    try {
      const response = await apiFetch("/api/auth/me", { method: "GET", headers: {} });
      if (response.ok) {
        window.location.replace(safeNext());
        return true;
      }
    } catch (e) {
      // Abaikan: pengguna belum memiliki sesi.
    }
    return false;
  }

  toggleButton.addEventListener("click", () => {
    const visible = passwordInput.type === "text";
    passwordInput.type = visible ? "password" : "text";
    toggleButton.textContent = visible ? "👁" : "🙈";
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearError();

    const identifier = document.getElementById("login-identifier").value.trim();
    const password = passwordInput.value;
    if (!identifier || !password) {
      showError("Email/username dan kata sandi wajib diisi.");
      return;
    }

    submitButton.disabled = true;
    submitButton.textContent = "Memeriksa...";

    try {
      const response = await apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ identifier, password }),
      });
      if (!response.ok) {
        showError(await errorMessage(response));
        return;
      }
      window.location.replace(safeNext());
    } catch (e) {
      showError("Tidak dapat menghubungi server. Periksa koneksi Anda.");
    } finally {
      submitButton.disabled = false;
      submitButton.textContent = "Masuk";
    }
  });

  tryExistingSession();
})();
