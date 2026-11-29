// Login page (only with TOOL_AUTH=session): name + password -> session
// cookie, then on to the tool.
"use strict";

const $ = id => document.getElementById(id);
function store(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* ignore */ } }
function load(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }

function texts() {
  applyTexts();
  document.title = `${t("login_title")} · ${t("login_tool")}`;
}

function showError(key) {
  $("login-error").textContent = t(key);
  $("login-error").hidden = false;
}

async function submit(event) {
  event.preventDefault();
  const user = $("login-user").value.trim();
  const password = $("login-password").value;
  $("login-error").hidden = true;
  if (!user || !password) { showError("login_wrong"); return; }
  $("login-button").disabled = true;
  try {
    const response = await fetch("api/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user, password })
    });
    if (response.ok) { location.replace("./"); return; }
    $("login-password").value = "";
    $("login-password").focus();
    showError(response.status === 429 ? "login_too_many"
              : response.status === 401 ? "login_wrong" : "login_error");
  } catch (e) {
    showError("login_error");
  } finally {
    $("login-button").disabled = false;
  }
}

async function init() {
  LANG = load("lang") || (navigator.language || "de").slice(0, 2);
  if (!["de", "fr", "en"].includes(LANG)) LANG = "de";
  $("language").value = LANG;
  texts();
  $("language").addEventListener("change", () => {
    LANG = $("language").value; store("lang", LANG); texts();
  });
  $("login-form").addEventListener("submit", submit);
  try {
    const me = await (await fetch("api/me")).json();
    if (me.user) { location.replace("./"); return; }        // logged in already
    const legal = await (await fetch("api/legal")).json();
    if (legal.enabled) {
      const links = legal.pages.filter(p => p !== "terms").map(p => {
        const a = document.createElement("a");
        a.href = `legal/${p}`; a.target = "_blank"; a.rel = "noopener";
        a.dataset.i18n = `legal_${p}`; a.textContent = t(`legal_${p}`);
        return a;
      });
      $("legal-links").replaceChildren(...links.flatMap((a, i) => i ? [" · ", a] : [a]));
      $("legal-links").hidden = false;
    }
  } catch (e) { /* the form works without */ }
}

init();
