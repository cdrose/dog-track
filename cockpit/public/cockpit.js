/* Stand-in for Cockpit's base1/cockpit.js, for the read-only Dog Tracking page that the dogtrack
 * server publishes to the LAN (server/dogtrack/public.py). Just the parts dogtrack.js uses:
 * cockpit.http(...).request (same-origin fetch to /api/v1, with close() like Cockpit's), cockpit.location
 * and "locationchanged". dogtrackReadOnly switches the page to its read-only mode. dev/serve.py reuses
 * this file (and turns read-only off unless run with --readonly). */
window.cockpit = (function () {
    const TIMEOUT_MS = 60000;            // backstop: dogtrack.js gives up on a request sooner and calls close()
    const listeners = {};
    const location = {
        get path() { return window.location.hash.replace(/^#\/?/, "").split("/").filter(Boolean); },
        go(p) { window.location.hash = "/" + (Array.isArray(p) ? p.join("/") : String(p).replace(/^\//, "")); },
    };
    window.addEventListener("hashchange", () => (listeners.locationchanged || []).forEach(f => f()));
    function http() {
        return {
            request(o) {
                const ctl = new AbortController();
                const timeout = AbortSignal.timeout(TIMEOUT_MS);
                const signal = AbortSignal.any ? AbortSignal.any([ctl.signal, timeout]) : timeout;
                const headers = Object.assign({}, o.headers);
                if (o.method !== "GET") {        // the server may refuse a write without these
                    headers["Content-Type"] = "application/json";
                    headers["X-Requested-With"] = "dogtrack";
                }
                const p = fetch(o.path, { method: o.method, headers, signal, body: o.method === "GET" ? undefined : o.body })
                    .then(r => r.text().then(t => {
                        if (!r.ok) { const e = new Error(r.status + " " + r.statusText + " " + t); e.status = r.status; throw e; }
                        return t;
                    }), e => {
                        throw new Error(e && e.name === "TimeoutError" ? "no answer from the server" : String((e && e.message) || e));
                    });
                p.close = () => ctl.abort();
                return p;
            },
        };
    }
    return {
        http, location, dogtrackReadOnly: true,
        addEventListener(n, f) { (listeners[n] = listeners[n] || []).push(f); },
    };
})();
