import { defineConfig } from "vite";

const api = new URL(process.env.SECOND_BRAIN_WEB_API_ORIGIN || "http://127.0.0.1:8000");
if (api.protocol !== "http:" || api.hostname !== "127.0.0.1" || api.origin !== api.href.slice(0, -1)) {
  throw new Error("The Web API origin must be a loopback HTTP origin.");
}

const proxy = {
  "^/api/ideas/": { target: api.origin, changeOrigin: true, rewrite: (path: string) => path.slice(4) },
  "^/(session|owner|projects|inbox|decisions|handoffs|evidence|testing|sources|captures|brief|rss|telegram-batches|telegram-topic-watch|research)(/|\\?|$)": {
    target: api.origin,
    changeOrigin: true,
  },
};

export default defineConfig({ server: { proxy }, preview: { proxy } });
