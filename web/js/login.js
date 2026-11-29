/**
 * Halaman login dashboard Safety AI: masuk + registrasi mandiri guru.
 * Akun guru baru menunggu verifikasi admin sebelum bisa login.
 */
(function () {
  "use strict";

  const loginForm = document.getElementById("login-form");
  const registerForm = document.getElementById("register-form");
  const loginView = document.getElementById("login-view");
  const registerView = document.getElementById("register-view");
  const loginError = document.getElementById("login-error");
  const registerError = document.getElementById("register-error");
  const registerSuccess = document.getElementById("register-success");
  const loginSubmit = document.getElementById("login-submit");
  const registerSubmit = document.getElementById("register-submit");

  const EYE_ICON =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>';
  const EYE_OFF_ICON =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z"/><path d="m3 3 18 18"/></svg>';

  function safeNext() {
    const value = new URLSearchParams(window.location.search).get("next") || "/";
    // Hanya izinkan path lokal agar tidak menjadi open redirect.
    return value.startsWith("/") && !value.startsWith("//") ? value : "/";
  }

  function showError(box, message) {
    box.textContent = message;
    box.classList.add("show");
  }

  function clearError(box) {
    box.textContent = "";
    box.classList.remove("show");
  }

  function clearSuccess() {
    registerSuccess.textContent = "";
    registerSuccess.classList.remove("show");
  }

  function switchView(name) {
    const registering = name === "register";
    loginView.hidden = registering;
    registerView.hidden = !registering;
    clearError(loginError);
    clearError(registerError);
    clearSuccess();
    if (registering) {
      document.getElementById("register-name").focus();
    } else {
      document.getElementById("login-identifier").focus();
    }
  }

  function apiFetch(path, options) {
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

  // Jika pengguna sudah memiliki sesi (atau cookie SIA), langsung masuk.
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

  function bindPasswordToggle(buttonId, inputId) {
    const button = document.getElementById(buttonId);
    const input = document.getElementById(inputId);
    if (!button || !input) return;
    button.addEventListener("click", () => {
      const visible = input.type === "text";
      input.type = visible ? "password" : "text";
      button.innerHTML = visible ? EYE_ICON : EYE_OFF_ICON;
      button.setAttribute("aria-label", visible ? "Tampilkan kata sandi" : "Sembunyikan kata sandi");
    });
  }

  bindPasswordToggle("login-toggle-password", "login-password");
  bindPasswordToggle("register-toggle-password", "register-password");

  document.getElementById("btn-show-register").addEventListener("click", () => switchView("register"));
  document.getElementById("btn-show-login").addEventListener("click", () => switchView("login"));

  loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearError(loginError);

    const identifier = document.getElementById("login-identifier").value.trim();
    const password = document.getElementById("login-password").value;
    if (!identifier || !password) {
      showError(loginError, "Email/username dan kata sandi wajib diisi.");
      return;
    }

    loginSubmit.disabled = true;
    loginSubmit.textContent = "Memeriksa...";

    try {
      const response = await apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ identifier, password }),
      });
      if (!response.ok) {
        showError(loginError, await errorMessage(response));
        return;
      }
      window.location.replace(safeNext());
    } catch (e) {
      showError(loginError, "Tidak dapat menghubungi server. Periksa koneksi Anda.");
    } finally {
      loginSubmit.disabled = false;
      loginSubmit.textContent = "Masuk";
    }
  });

  registerForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearError(registerError);
    clearSuccess();

    const name = document.getElementById("register-name").value.trim();
    const email = document.getElementById("register-email").value.trim();
    const password = document.getElementById("register-password").value;
    if (!name || !email || !password) {
      showError(registerError, "Nama, email, dan kata sandi wajib diisi.");
      return;
    }
    if (password.length < 6) {
      showError(registerError, "Kata sandi minimal 6 karakter.");
      return;
    }

    registerSubmit.disabled = true;
    registerSubmit.textContent = "Mengirim...";

    try {
      const response = await apiFetch("/api/auth/register", {
        method: "POST",
        body: JSON.stringify({ name, email, password, role: "guru" }),
      });
      if (!response.ok) {
        showError(registerError, await errorMessage(response));
        return;
      }
      const body = await response.json().catch(() => ({}));
      registerSuccess.textContent =
        body.message ||
        `Pendaftaran ${email} berhasil. Silakan tunggu verifikasi dari administrator sekolah.`;
      registerSuccess.classList.add("show");
      registerForm.reset();
    } catch (e) {
      showError(registerError, "Tidak dapat menghubungi server. Periksa koneksi Anda.");
    } finally {
      registerSubmit.disabled = false;
      registerSubmit.textContent = "Kirim Pendaftaran";
    }
  });

  tryExistingSession();
})();
