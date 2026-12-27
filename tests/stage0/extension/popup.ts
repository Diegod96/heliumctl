async function renderConsent() {
  const root = document.querySelector("main")!;
  root.replaceChildren();
  const items = await chrome.runtime.sendMessage({ list: true });
  for (const { id, code, alias, origin, state, expires } of items) {
    const row = document.createElement("section");
    const label = document.createElement("strong");
    label.textContent = [alias, code].join(" • ");
    const scope = document.createElement("p");
    scope.textContent = origin;
    const time = document.createElement("p");
    time.textContent =
      state + " until " + new Date(expires).toLocaleTimeString();
    row.append(label, scope, time);
    for (const decision of state === "pending" ? ["Allow", "Deny"] : ["Stop"]) {
      const button = document.createElement("button");
      button.textContent = decision;
      button.onclick = async (event) => {
        if (!event.isTrusted) return;
        button.disabled = true;
        await chrome.runtime.sendMessage({ id, decision });
        await renderConsent();
      };
      row.append(button);
    }
    root.append(row);
  }
  if (!items.length) root.textContent = "No open sessions";
}
void renderConsent();
