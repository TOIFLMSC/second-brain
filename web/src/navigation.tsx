import { createContext, useContext, useEffect, useLayoutEffect, useState } from "react";
import type { ComponentPropsWithRef, PropsWithChildren } from "react";
import { withQuery } from "./api";

type Values = Record<string, string | number | undefined | null>;

export function locationFor(view: string, values: Values = {}) {
  return withQuery("", { view, ...values });
}

export function ideaLocation(id: string, values: Values = {}) {
  return withQuery(`/ideas/${encodeURIComponent(id)}`, values);
}

function pageQuery(route: string) {
  const [path, search = ""] = route.split("?", 2);
  const query = new URLSearchParams(search);
  const idea = /^\/ideas\/([0-9a-f-]{36})\/?$/i.exec(path);
  if (idea) { query.set("view", "idea"); query.set("id", idea[1]); }
  return query;
}

const currentRoute = () => window.location.pathname + window.location.search;

type Navigation = {
  location: string;
  restoring: boolean;
  back: (fallback: string, sourceView: string) => void;
  go: (to: string, replace?: boolean) => void;
};

const NavigationContext = createContext<Navigation | null>(null);

function focusMain() {
  (document.querySelector<HTMLElement>(".reading #detail-title") ??
    document.querySelector<HTMLElement>("#page-title") ??
    document.querySelector<HTMLElement>("main"))?.focus({ preventScroll: true });
}

export function Navigator({ children }: PropsWithChildren) {
  const [route, setRoute] = useState(currentRoute);
  const location = pageQuery(route).toString();
  const [restoring, setRestoring] = useState(false);

  useEffect(() => {
    const restore = () => {
      setRestoring(true);
      setRoute(currentRoute());
    };
    window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, []);

  useEffect(() => {
    if (!restoring) return;
    const { focus, scroll } = window.history.state ?? {};
    const restore = () => {
      const target = typeof focus === "string" && document.getElementById(focus);
      const current = new URLSearchParams(location).get("view") ?? "inbox";
      const ready = current === "inbox" ? ".inbox-list [data-inbox-ready], .login"
        : current === "telegram-batch" ? ".telegram-batch[data-page-ready], .login" : "[data-page-ready], .login";
      if ((!target || current === "inbox") && !document.querySelector(ready)) return;
      if (target) {
        for (let details = target.closest("details"); details; details = details.parentElement?.closest("details") ?? null) {
          details.open = true;
        }
        target.focus({ preventScroll: true });
      }
      else focusMain();
      window.scrollTo(0, typeof scroll === "number" ? scroll : 0);
      setRestoring(false);
    };
    const observer = new MutationObserver(restore);
    observer.observe(document.querySelector("main") ?? document.body, { childList: true, subtree: true });
    restore();
    return () => observer.disconnect();
  }, [location, restoring]);

  const go = (to: string, replace = false) => {
    const destination = to.startsWith("?") ? `/${to}` : to;
    if (destination === currentRoute()) return;
    if (replace) history.replaceState(history.state, "", destination);
    else {
      const current = pageQuery(currentRoute()).get("view") ?? "inbox";
      const next = pageQuery(destination).get("view");
      const batchEntry = current === "inbox" && next === "telegram-batch";
      const batchSteps = history.state?.batchDepth;
      const batchDepth = batchEntry ? 1
        : current === "telegram-batch" && next === "telegram-batch" && typeof batchSteps === "number" ? batchSteps + 1 : undefined;
      const entrance = (current === "inbox" && (next === "idea" || next === "capture-detail")) || batchDepth !== undefined;
      const parents = history.state?.groupingDepth;
      const groupingDepth = next === "grouping" && current === "today" ? 1
        : next === "grouping" && current === "grouping" && typeof parents === "number" ? parents + 1 : undefined;
      history.replaceState({
        ...history.state, focus: document.activeElement?.id, scroll: window.scrollY,
      }, "");
      history.pushState({ from: current, inboxPages: entrance ? history.state?.inboxPages : 0, groupingDepth, batchDepth }, "", destination);
    }
    setRoute(destination);
    setRestoring(false);
    window.scrollTo(0, 0);
  };
  const back = (fallback: string, sourceView: string) => {
    const depth = history.state?.groupingDepth;
    const batchDepth = history.state?.batchDepth;
    const current = pageQuery(currentRoute()).get("view");
    if (current === "grouping" && sourceView === "today" && typeof depth === "number" && depth > 0) history.go(-depth);
    else if (current === "telegram-batch" && sourceView === "inbox" && typeof batchDepth === "number" && batchDepth > 0) history.go(-batchDepth);
    else if (sourceView === "search" && history.state?.from && pageQuery(currentRoute()).get("from") === "search") history.back();
    else if (history.state?.from === sourceView) history.back();
    else go(fallback);
  };

  return <NavigationContext.Provider value={{ location, restoring, back, go }}>{children}</NavigationContext.Provider>;
}

export function useNavigation() {
  const navigation = useContext(NavigationContext);
  if (!navigation) throw new Error("Missing navigation provider");
  return navigation;
}

export function usePageFocus() {
  const { location } = useNavigation();
  useLayoutEffect(() => { focusMain(); }, [location]);
}

export function Link({
  href = "", onClick, ...rest
}: ComponentPropsWithRef<"a">) {
  const { go } = useNavigation();
  return <a {...rest} href={href.startsWith("?") ? `/${href}` : href} onClick={(event) => {
    onClick?.(event);
    if (event.defaultPrevented || event.button || event.altKey || event.ctrlKey ||
      event.metaKey || event.shiftKey || !(href.startsWith("?") || href.startsWith("/ideas/"))) return;
    event.preventDefault();
    go(href);
  }} />;
}
