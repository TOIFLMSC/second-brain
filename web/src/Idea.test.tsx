import { describe, expect, it } from "vitest";
import { ApiError, dateLabel, withQuery } from "./api";

describe("decision routes", () => {
  it("keeps the fixed historical version and both journal filters", () => {
    const url = withQuery("", { view: "idea", version: 1, q: "часовой пояс", date: "2026-12-05", project: null });
    const params = new URLSearchParams(url);
    expect(params.get("version")).toBe("1");
    expect(params.get("q")).toBe("часовой пояс");
    expect(params.get("date")).toBe("2026-12-05");
    expect(params.has("project")).toBe(false);
  });

  it("distinguishes a replaced edition from unrelated conflicts", () => {
    const stale = new ApiError(409, { code: "stale_proposal", current_version: 2 });
    expect(stale.code).toBe("stale_proposal");
    expect(stale.currentVersion).toBe(2);
    expect(new ApiError(409, { code: "project_archived" }).currentVersion).toBeNull();
  });

  it("displays the same UTC date as the journal search", () => {
    expect(dateLabel("2026-12-05T23:45:00Z")).toContain("5 декабря");
  });
});
