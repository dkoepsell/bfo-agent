// Sign-in overlay: members (email + password, shared library) or guests
// (own Anthropic key, private scratch work, deleted on sign-out / after TTL).
// Loaded before the page script; wraps fetch so any 401 from the API brings
// the overlay back instead of failing silently.
(function () {
  const API_BASE = window.location.protocol === "file:"
    ? "http://localhost:5000"
    : window.location.port === "5000" ? "" : "/api";

  const css = `
  #authOverlay{position:fixed;inset:0;background:rgba(20,24,31,.72);z-index:9999;
    display:none;align-items:center;justify-content:center;font-family:inherit}
  #authOverlay .box{background:#fff;color:#1d2430;border-radius:10px;padding:24px 28px;
    width:min(760px,94vw);display:grid;grid-template-columns:1fr 1fr;gap:28px;
    box-shadow:0 10px 40px rgba(0,0,0,.35)}
  #authOverlay h2{margin:0 0 6px;font-size:17px}
  #authOverlay p{margin:0 0 12px;font-size:13px;color:#4a5568;line-height:1.4}
  #authOverlay input{width:100%;box-sizing:border-box;padding:8px;margin:0 0 8px;
    border:1px solid #cbd2dc;border-radius:6px;font:inherit}
  #authOverlay button{padding:8px 14px;border:0;border-radius:6px;background:#2b6cb0;
    color:#fff;font:inherit;cursor:pointer}
  #authOverlay .err{color:#c53030;font-size:13px;min-height:18px}
  #authBadge{position:fixed;top:8px;right:12px;z-index:9000;font-size:12px;
    background:#edf2f7;color:#1d2430;border:1px solid #cbd2dc;border-radius:14px;padding:3px 10px}
  #authBadge a{margin-left:8px;cursor:pointer;color:#2b6cb0}
  @media (max-width:640px){#authOverlay .box{grid-template-columns:1fr}}`;

  const html = `
  <div id="authOverlay"><div class="box">
    <form id="memberForm">
      <h2>Member sign-in</h2>
      <p>Access the stored ontology library.</p>
      <input id="authEmail" type="email" placeholder="email" autocomplete="username" required>
      <input id="authPw" type="password" placeholder="password" autocomplete="current-password" required>
      <div class="err" id="memberErr"></div>
      <button type="submit">Sign in</button>
    </form>
    <form id="guestForm">
      <h2>Continue as guest</h2>
      <p>Use your own Anthropic API key. Your work is private to you and is
        <b>not stored</b>: download your ontology before you sign out.
        Everything is deleted on sign-out or after 24 hours.</p>
      <input id="authKey" type="password" placeholder="sk-ant-..." autocomplete="off" required>
      <div class="err" id="guestErr"></div>
      <button type="submit">Start guest session</button>
    </form>
  </div></div>
  <div id="authBadge" style="display:none"></div>`;

  const realFetch = window.fetch.bind(window);
  let overlayShown = false;

  function show(on) {
    const o = document.getElementById("authOverlay");
    if (o) o.style.display = on ? "flex" : "none";
    overlayShown = on;
  }

  async function post(path, body) {
    const r = await realFetch(API_BASE + path, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    let data = {};
    try { data = await r.json(); } catch (_) { /* empty */ }
    return { ok: r.ok, data };
  }

  function badge(me) {
    const b = document.getElementById("authBadge");
    if (!b) return;
    if (!me || !me.authenticated) { b.style.display = "none"; return; }
    const who = me.kind === "member"
      ? `Member: ${me.email}`
      : `Guest (key …${me.key_hint || ""}), not stored`;
    b.textContent = who;
    if (me.kind === "member") {
      const pw = document.createElement("a");
      pw.textContent = "change password";
      pw.onclick = changePassword;
      b.appendChild(pw);
    }
    const out = document.createElement("a");
    out.textContent = "sign out";
    out.onclick = signOut;
    b.appendChild(out);
    b.style.display = "block";
  }

  async function changePassword() {
    const old_password = prompt("Current password:");
    if (old_password == null) return;
    const new_password = prompt("New password (at least 12 characters):");
    if (new_password == null) return;
    const r = await post("/auth/password", { old_password, new_password });
    alert(r.ok ? "Password changed." : (r.data.error || "Could not change password"));
  }

  async function signOut() {
    const me = window.BFO_ME;
    if (me && me.kind === "guest" && !confirm(
      "Signing out deletes your guest ontologies and jobs now. Download anything you need first. Sign out?")) return;
    await post("/auth/logout");
    window.location.reload();
  }

  async function refreshMe() {
    const r = await realFetch(API_BASE + "/auth/me", { credentials: "same-origin" });
    const me = await r.json();
    window.BFO_ME = me;
    badge(me);
    return me;
  }

  // Any API 401 => show the sign-in overlay.
  window.fetch = async function (input, init) {
    const r = await realFetch(input, init);
    if (r.status === 401 && !overlayShown) {
      const url = typeof input === "string" ? input : (input && input.url) || "";
      if (!url.includes("/auth/")) show(true);
    }
    return r;
  };

  document.addEventListener("DOMContentLoaded", async () => {
    const style = document.createElement("style");
    style.textContent = css;
    document.head.appendChild(style);
    document.body.insertAdjacentHTML("beforeend", html);

    document.getElementById("memberForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const r = await post("/auth/login", {
        email: document.getElementById("authEmail").value,
        password: document.getElementById("authPw").value,
      });
      if (r.ok) window.location.reload();
      else document.getElementById("memberErr").textContent = r.data.error || "sign-in failed";
    });
    document.getElementById("guestForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      document.getElementById("guestErr").textContent = "Checking key…";
      const r = await post("/auth/guest", { api_key: document.getElementById("authKey").value });
      if (r.ok) window.location.reload();
      else document.getElementById("guestErr").textContent = r.data.error || "could not start guest session";
    });

    try {
      const me = await refreshMe();
      if (!me.authenticated && me.auth_required) show(true);
    } catch (_) { /* server down: page shows its own errors */ }
  });
})();
