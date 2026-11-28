/**
 * ui.js - Logika TAMPILAN saja (tidak menyentuh backend).
 * Dimuat setelah app.js. Semua yang terhubung ke API tetap ada di app.js.
 */
(function () {
    // ---------- Toast ----------
    const toastEl = document.getElementById("toast");
    let toastTimer = null;
    if (typeof window.showToast !== "function") {
        window.showToast = function (msg) {
            if (!toastEl) return;
            toastEl.textContent = msg;
            toastEl.classList.add("show");
            clearTimeout(toastTimer);
            toastTimer = setTimeout(() => toastEl.classList.remove("show"), 2600);
        };
    }

    // ---------- Tanggal hari ini (jam digital diisi app.js) ----------
    const dateEl = document.getElementById("today-date");
    if (dateEl) {
        dateEl.textContent = new Date().toLocaleDateString("id-ID", {
            weekday: "long", day: "numeric", month: "long", year: "numeric",
        });
    }

    // ---------- Tab kamera ----------
    const tabs = document.querySelectorAll(".cam-tab");
    const panes = document.querySelectorAll(".cam-pane");
    tabs.forEach((tab) => {
        tab.addEventListener("click", () => {
            tabs.forEach((t) => t.classList.toggle("active", t === tab));
            panes.forEach((p) => p.classList.toggle("active", p.dataset.cam === tab.dataset.cam));
        });
    });

    // ---------- Status offline/online per kamera ----------
    // app.js sudah memakai img.onerror; di sini cukup menambah listener terpisah.
    document.querySelectorAll(".cam-pane").forEach((pane) => {
        const img = pane.querySelector(".video-stream");
        if (!img) return;
        img.addEventListener("load", () => pane.classList.remove("offline"));
        img.addEventListener("error", () => pane.classList.add("offline"));
    });

    // ---------- Efek alert-active: class dipasang app.js pada .cam-pane (sudah di-style) ----------

    // ---------- "Anak Terdeteksi" mengikuti data telemetri kamera kelas ----------
    const tracksEl = document.getElementById("tracks-kelas");
    const detectedEl = document.getElementById("stat-detected");
    if (tracksEl && detectedEl) {
        new MutationObserver(() => {
            const n = parseInt(tracksEl.textContent, 10);
            detectedEl.textContent = (Number.isNaN(n) ? 0 : n) + " Anak";
        }).observe(tracksEl, { childList: true, characterData: true, subtree: true });
    }

    // ---------- Dropdown akun ----------
    const userPill = document.getElementById("user-pill");
    const dropdown = document.getElementById("user-dropdown");
    if (userPill && dropdown) {
        userPill.addEventListener("click", (e) => {
            e.stopPropagation();
            const open = dropdown.classList.toggle("open");
            userPill.setAttribute("aria-expanded", String(open));
        });
        document.addEventListener("click", (e) => {
            if (!dropdown.contains(e.target)) {
                dropdown.classList.remove("open");
                userPill.setAttribute("aria-expanded", "false");
            }
        });
    }

    // ---------- Tombol statis ----------
    document.querySelectorAll('[data-action="playback"]').forEach((b) =>
        b.addEventListener("click", () => showToast("Fitur playback belum tersedia."))
    );
    const histBtn = document.querySelector('[data-action="history"]');
    if (histBtn) histBtn.addEventListener("click", () => showToast("Riwayat percakapan belum tersedia."));

    const landscape = document.getElementById("link-landscape");
    if (landscape) {
        landscape.addEventListener("click", (e) => {
            e.preventDefault();
            const active = document.querySelector(".cam-pane.active .video-wrapper");
            if (active && typeof toggleFullscreen === "function") toggleFullscreen(active.id);
        });
    }

    // ---------- BinaBot (terhubung ke Kak Bina) ----------
    const chatBody = document.getElementById("chat-body");
    const chatText = document.getElementById("chat-text");
    const chatSend = document.getElementById("chat-send");
    const CHAT_API = "https://kak-bina.up.railway.app/api/chat/stream";
    let chatHistory = []; // {role: "user"|"assistant", content: string}
    let chatBusy = false;

    function renderChatMd(text) {
        if (!(window.marked && window.DOMPurify)) return null;
        try {
            let html = window.marked.parse(text || "", { gfm: true, breaks: true });
            html = html.replace(/<table>/g, '<div class="tw"><table>').replace(/<\/table>/g, '</table></div>');
            return window.DOMPurify.sanitize(html);
        } catch (e) {
            return null;
        }
    }

    function setBotBubble(bubble, text) {
        if (!bubble) return;
        const html = renderChatMd(text);
        if (html != null) {
            bubble.innerHTML = html;
            bubble.classList.add("md");
            bubble.style.whiteSpace = "normal";
        } else {
            bubble.textContent = text || "";
            bubble.classList.remove("md");
            bubble.style.whiteSpace = "pre-wrap";
        }
    }

    function addMsg(text, who) {
        if (!chatBody) return null;
        const wrap = document.createElement("div");
        wrap.className = "msg " + who;
        const bubble = document.createElement("div");
        bubble.className = "bubble";
        if (who === "user") {
            bubble.style.whiteSpace = "pre-wrap";
            bubble.textContent = text || "";
        } else {
            // placeholder/status awal; konten final/delta akan dirender sebagai Markdown
            bubble.style.whiteSpace = "pre-wrap";
            bubble.textContent = text || "";
        }
        const time = document.createElement("small");
        time.textContent = "Sekarang";
        wrap.append(bubble, time);
        chatBody.appendChild(wrap);
        chatBody.scrollTop = chatBody.scrollHeight;
        return { wrap, bubble, time };
    }

    function setChatBusy(busy) {
        chatBusy = busy;
        if (chatSend) chatSend.disabled = busy;
        if (chatText) chatText.disabled = busy;
    }

    async function sendChat(text) {
        text = (text || (chatText ? chatText.value : "") || "").trim();
        if (!text || chatBusy || !chatBody) return;
        if (chatText) chatText.value = "";

        addMsg(text, "user");
        const history = chatHistory.slice(-8);
        chatHistory.push({ role: "user", content: text });

        const bot = addMsg("Sedang memproses...", "bot");
        if (!bot) return;
        const bubble = bot.bubble;

        setChatBusy(true);
        let acc = "";
        let gotDelta = false;
        let fin = null;
        let streamErr = null;

        try {
            const r = await fetch(CHAT_API, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ message: text, history }),
            });
            if (!r.ok || !r.body) {
                let detail = "HTTP " + r.status;
                try { detail = (await r.json()).detail || detail; } catch (e) {}
                throw new Error(detail);
            }

            const reader = r.body.getReader();
            const dec = new TextDecoder();
            let buf = "";
            const handle = (ev, d) => {
                if (ev === "delta") {
                    const chunk = d && typeof d.text === "string" ? d.text : "";
                    if (!chunk) return;
                    if (!gotDelta) { acc = ""; gotDelta = true; }
                    acc += chunk;
                    setBotBubble(bubble, acc);
                    chatBody.scrollTop = chatBody.scrollHeight;
                } else if (ev === "final") {
                    fin = d || null;
                } else if (ev === "error") {
                    streamErr = (d && (d.detail || d.message)) || "Terjadi gangguan. Coba lagi sebentar ya.";
                }
            };

            for (;;) {
                const { value, done } = await reader.read();
                if (done) break;
                buf += dec.decode(value, { stream: true });
                let i;
                while ((i = buf.indexOf("\n\n")) >= 0) {
                    const block = buf.slice(0, i);
                    buf = buf.slice(i + 2);
                    let ev = "message";
                    let data = "";
                    block.split("\n").forEach((l) => {
                        if (l.startsWith("event:")) ev = l.slice(6).trim();
                        else if (l.startsWith("data:")) data += l.slice(5).trim();
                    });
                    if (data) {
                        try { handle(ev, JSON.parse(data)); } catch (e) {}
                    }
                }
            }

            if (fin) {
                const answer = typeof fin.answer === "string" ? fin.answer : acc;
                setBotBubble(bubble, answer || "(Tidak ada jawaban.)");
                chatHistory.push({ role: "assistant", content: answer || "" });
            } else if (acc) {
                let out = acc;
                if (streamErr) out = acc + "\n\n_(" + streamErr + ")_";
                setBotBubble(bubble, out);
                chatHistory.push({ role: "assistant", content: acc });
            } else {
                throw new Error(streamErr || "Koneksi terputus. Coba lagi sebentar ya.");
            }
        } catch (e) {
            const msg = (e instanceof TypeError)
                ? "Tidak dapat terhubung ke Kak Bina. Periksa koneksi internet/server dan coba lagi."
                : (e.message || "Terjadi kesalahan. Coba lagi.");
            bubble.classList.remove("md");
            bubble.style.whiteSpace = "pre-wrap";
            bubble.textContent = "Maaf, " + msg;
            // hapus pesan user dari riwayat agar tidak mengganggu konteks saat gagal
            if (chatHistory.length && chatHistory[chatHistory.length - 1].role === "user") {
                chatHistory.pop();
            }
            if (typeof showToast === "function") showToast("Gagal menghubungi Kak Bina.");
        } finally {
            setChatBusy(false);
            chatBody.scrollTop = chatBody.scrollHeight;
            if (chatText) chatText.focus();
        }
    }

    if (chatSend) chatSend.addEventListener("click", () => sendChat());
    if (chatText) chatText.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            sendChat();
        }
    });
    document.querySelectorAll(".suggest").forEach((b) =>
        b.addEventListener("click", () => sendChat(b.textContent || ""))
    );
})();