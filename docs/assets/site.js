function selectTab(tabs, tab) {
  for (const other of tabs) {
    const selected = other === tab;
    other.setAttribute("aria-selected", String(selected));
    other.tabIndex = selected ? 0 : -1;
    document.getElementById(other.getAttribute("aria-controls")).hidden = !selected;
  }
}

function bindTabs(list, startId) {
  const tabs = [...list.querySelectorAll('[role="tab"]')];
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => selectTab(tabs, tab));
    tab.addEventListener("keydown", (event) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!step) return;
      const next = tabs[(index + step + tabs.length) % tabs.length];
      selectTab(tabs, next);
      next.focus();
    });
  });
  const start = tabs.find((t) => t.id === startId);
  if (start) selectTab(tabs, start);
}

function visitorSystem() {
  const platform = (navigator.userAgentData?.platform || navigator.platform || "").toLowerCase();
  if (platform.includes("mac")) return "tab-mac";
  if (platform.includes("linux") && !/android/i.test(navigator.userAgent)) return "tab-linux";
  return "tab-win";
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const area = Object.assign(document.createElement("textarea"), { value: text });
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
}

function addCopyButton(block) {
  const button = Object.assign(document.createElement("button"), { type: "button", textContent: "Copy" });
  button.addEventListener("click", async () => {
    const lines = block.querySelector("code").textContent.split("\n");
    await copyText(lines.map((line) => line.replace(/\s+#.*$/, "")).join("\n"));
    button.textContent = "Copied";
    button.classList.add("done");
    setTimeout(() => { button.textContent = "Copy"; button.classList.remove("done"); }, 1600);
  });
  block.append(button);
}

for (const list of document.querySelectorAll('[role="tablist"]')) bindTabs(list, visitorSystem());
for (const block of document.querySelectorAll(".cmd")) addCopyButton(block);
