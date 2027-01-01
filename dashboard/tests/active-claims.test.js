import { describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { JSDOM } from "jsdom";

const read = (p) => readFileSync(new URL("../redesign/" + p, import.meta.url), "utf8");

function setup(result, url = "https://example.org/#activity") {
  const { window } = new JSDOM('<div id="act-mount"></div>', { runScripts: "outside-only", url });
  window.fetch = async (path) => {
    if (path !== "/v1/file-claims") throw new Error("events offline");
    return { ok: true, json: async () => result };
  };
  for (const file of ["snapshot.js", "data.js", "sections/activity.js"]) window.eval(read(file));
  return window;
}

describe("active file claims on Activity", () => {
  it("clears details on leaving Activity and ignores a late response after forgetting credentials", async () => {
    const { window: w } = new JSDOM(read("app.html"), {
      runScripts: "outside-only", url: "https://example.org/#activity",
    });
    try {
      w.Landing = { render: vi.fn() };
      w.fetch = async (path, opts) => {
        if (path !== "/v1/file-claims") throw new Error("offline");
        return { ok: true, json: async () => opts.headers["X-Unitares-Operator"]
          ? { claims: [{ holder: "owner", path: "/private", reason: "fix", expires_at: "2026-12-31T00:00:00Z" }] }
          : { totals: { files: 1, holders: 1 } } };
      };
      for (const file of ["data.js", "sections/activity.js"]) w.eval(read(file));
      w.DATA.setOperatorToken("test-operator");
      w.eval([...w.document.scripts].find((s) => s.textContent.includes("function activateSection")).textContent);
      const mount = w.document.getElementById("act-mount");
      await vi.waitFor(() => expect(mount.textContent).toContain("/private"));
      const pending = w.Activity.load();
      w.document.querySelector('#nav [data-section="security"]').click();
      expect(mount.textContent).not.toContain("/private");
      w.DATA.setOperatorToken("");
      await pending;
      expect(mount.textContent).not.toContain("/private");
      w.document.querySelector('#nav [data-section="activity"]').click();
      await vi.waitFor(() => expect(mount.textContent).toContain("1 file claimed by 1 agent"));
      expect(mount.textContent).not.toContain("/private");
    } finally {
      w.close();
    }
  });

  it("renders safely even with the events feed down and updates after release", async () => {
    const response = { claims: [{
      path: "/src/<img>", holder: "<script>owner", reason: "check <b>login", work: "shop#12",
      expires_at: "2026-12-31T00:00:00Z",
    }], has_more: true };
    const w = setup(response);
    await w.Activity.load();
    const panel = w.document.querySelector("section");
    expect(panel.textContent).toContain("check <b>login");
    expect(panel.textContent).toContain("shop#12");
    expect(panel.textContent).toContain("Showing the newest 1");
    expect(panel.querySelector("time").dateTime).toBe(response.claims[0].expires_at);
    expect(panel.querySelector("script,img")).toBeNull();
    expect(panel.querySelectorAll("b")).toHaveLength(1);
    expect(panel.querySelector("b").textContent).toBe("<script>owner");
    response.claims = [];
    response.has_more = false;
    await w.Activity.load();
    expect(w.document.body.textContent).toContain("No active file claims");
    expect(w.document.body.textContent).not.toContain("shop#12");
  });

  it("renders the summary without exposing any example work", async () => {
    const w = setup({ totals: { files: 5, holders: 2 } });
    await w.Activity.load();
    expect(w.document.body.textContent).toContain("5 files claimed by 2 agents");
    expect(w.document.body.textContent).not.toContain("demo/shop");
  });

  it("separates unavailable, empty and offline example data", async () => {
    const w = setup({ claims: [{}] });
    await w.Activity.load();
    expect(w.document.body.textContent).toContain("Could not read file claims");
    expect(w.document.body.textContent).not.toContain("No active file claims");
    const preview = setup(null, "file:///demo/app.html");
    await preview.Activity.load();
    expect(preview.document.querySelector("section").textContent).toContain("snapshot");
    expect(preview.document.body.textContent).toContain("demo/shop");
  });
});
