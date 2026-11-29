// TMS Tracker — runs inside the carrier's page (MAIN world) so it can see the responses the page
// itself receives. It never makes requests of its own: it only copies JSON responses the page
// already got and hands them to carrier.js (isolated world), which decides what goes to TMS.
(function () {
  if (window.__tmsTrackerHooked) return;
  window.__tmsTrackerHooked = true;
  const MAX = 3000000;
  const post = (url, body) => {
    if (typeof body !== "string" || !body || body.length > MAX) return;
    window.postMessage({ __tmsTracker: "response", url: String(url), body: body }, window.location.origin);
  };
  const isJson = (ct) => /json/i.test(ct || "");

  const origFetch = window.fetch;
  if (origFetch) {
    window.fetch = function () {
      const p = origFetch.apply(this, arguments);
      p.then(function (res) {
        try {
          if (res && isJson(res.headers.get("content-type"))) res.clone().text().then(function (t) { post(res.url, t); }, function () {});
        } catch (e) { /* never disturb the page */ }
      }, function () {});
      return p;
    };
  }

  const open = XMLHttpRequest.prototype.open;
  const send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__tmsUrl = url;
    return open.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    this.addEventListener("load", function () {
      try {
        if (!isJson(this.getResponseHeader("content-type"))) return;
        let t = null;
        if (this.responseType === "" || this.responseType === "text") t = this.responseText;
        else if (this.responseType === "json" && this.response != null) t = JSON.stringify(this.response);
        post(this.responseURL || this.__tmsUrl, t);
      } catch (e) { /* ignore */ }
    });
    return send.apply(this, arguments);
  };
})();
