import { defineConfig } from "@playwright/test";

const api = "http://127.0.0.1:8737";
const web = "http://127.0.0.1:8738";
const python = process.platform === "win32" ? "..\\.venv\\Scripts\\python.exe" : "../.venv/bin/python";

export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  use: {
    baseURL: web,
    viewport: { width: 360, height: 800 },
    trace: "retain-on-failure",
    launchOptions: process.env.SECOND_BRAIN_CHROME_PATH ? {
      executablePath: process.env.SECOND_BRAIN_CHROME_PATH,
    } : undefined,
  },
  webServer: [
    { command: `${python} e2e/server.py`, url: api + "/healthz", reuseExistingServer: false },
    {
      command: "pnpm preview --port 8738",
      env: { SECOND_BRAIN_WEB_API_ORIGIN: api },
      url: web, reuseExistingServer: false,
    },
  ],
});
