// Native media elements bypass window.fetch. Ask the originating page to perform
// the same authenticated request. No credential is stored in the worker.
self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", event => {
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin || !/^\/research\/[a-f0-9-]{36}\/media$/.test(url.pathname)) return;
  event.respondWith((async () => {
    const page = await self.clients.get(event.clientId);
    if (!page || event.request.method !== "GET" || !url.searchParams.has("asset")) return Response.error();
    const channel = new MessageChannel();
    return new Promise(resolve => {
      const timer = setTimeout(() => resolve(Response.error()), 55000);
      channel.port1.onmessage = ({data}) => {
        clearTimeout(timer);
        channel.port1.close();
        resolve(data ? new Response(data.body, {status:data.status, headers:data.headers}) : Response.error());
      };
      page.postMessage({path:url.pathname + url.search, byte_range:event.request.headers.get("Range") || ""},
                       [channel.port2]);
    });
  })());
});
