// Filter groups, and the tables of the Admin tab, stay as the visitor left them when that part of the page is replaced.
let groups = {};
document.addEventListener("htmx:beforeSwap", () => {
  groups = Object.fromEntries([...document.querySelectorAll("aside details[id], #live details[id]")].map((d) => [d.id, d.open]));
});
document.addEventListener("htmx:afterSwap", () => {
  for (const [id, open] of Object.entries(groups)) {
    const group = document.getElementById(id);
    if (group) group.open = open;
  }
});

// Counts that a job was opened, by company. Nothing about the visitor is sent.
for (const type of ["click", "auxclick"]) {
  document.addEventListener(type, (event) => {
    const job = event.target.closest(".jobs a[target=_blank]");
    if (!job || event.button > 1) return;
    const page = job.closest("tr").querySelector('a[href^="/companies/"]')?.pathname ?? location.pathname;
    navigator.sendBeacon("/click/" + page.split("/")[2]);
  });
}

// The Feedback button opens the form as a window. Without JavaScript it's an ordinary page.
document.addEventListener("click", async (event) => {
  const dialog = document.getElementById("feedback");
  if (!dialog) return;
  if (event.target.closest("#feedback-open")) {
    event.preventDefault();
    // A message that was typed but not sent is still there when the window is opened again.
    if (!document.getElementById("feedback-text")) {
      await htmx.ajax("GET", "/feedback", { target: "#feedback-body", select: "#feedback-body", swap: "outerHTML ignoreTitle:true" });
    }
    const page = dialog.querySelector("input[name=page]");
    if (page) page.value = location.pathname + location.search;
    dialog.showModal();
    document.getElementById("feedback-text")?.focus();
  } else if (event.target.closest("[data-close]")) {
    event.preventDefault();
    dialog.close();
  }
});
