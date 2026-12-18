/* Dashboard interactivity: control writes and risk overrides. */
(function () {
  "use strict";

  async function postJSON(url, body) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  const buttons = document.querySelectorAll("[data-action]");
  buttons.forEach((btn) => {
    btn.addEventListener("click", async () => {
      const action = btn.getAttribute("data-action");
      if (action === "kill" && !window.confirm("Emergency shutdown will stop the engine and flatten every position. Continue?")) {
        return;
      }
      if (action === "flatten" && !window.confirm("Request a flatten of all open positions?")) {
        return;
      }
      btn.disabled = true;
      try {
        await postJSON("/api/control", { action, reason: "dashboard" });
        window.location.reload();
      } catch (err) {
        btn.disabled = false;
        window.alert("Control request failed: " + err.message);
      }
    });
  });

  const form = document.getElementById("riskform");
  if (form) {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const body = {};
      for (const el of form.querySelectorAll("input[name]")) {
        body[el.name] = el.value;
      }
      try {
        const out = await postJSON("/api/risk", body);
        const note = document.getElementById("risksaved");
        const keys = Object.keys(out.changed || {});
        if (note) {
          note.textContent = keys.length
            ? "Saved: " + keys.join(", ") + " — applied on the next engine loop."
            : "Nothing changed or values rejected by validation.";
        }
      } catch (err) {
        window.alert("Could not save overrides: " + err.message);
      }
    });
  }

  // Overview refresh: reload while the engine keeps publishing state.
  if (document.querySelector(".statusline")) {
    setTimeout(() => window.location.reload(), 30000);
  }
})();
