// TMS Tracker — runs on TMS pages. Hands the extension your TMS sign-in (so captures are saved
// under your account) and passes on which container you clicked "Track" for.
(function () {
  const VERSION = chrome.runtime.getManifest().version;
  document.documentElement.dataset.tmsTracker = VERSION;   // lets TMS pages know it's installed

  function syncToken() {
    const token = localStorage.getItem("tms_token");
    chrome.runtime.sendMessage({ type: "token", token: token, base: location.origin });
  }
  syncToken();
  window.addEventListener("storage", function (e) { if (e.key === "tms_token") syncToken(); });
  setInterval(syncToken, 5 * 60 * 1000);

  window.addEventListener("message", function (ev) {
    if (ev.source !== window || !ev.data || ev.data.source !== "tms-page") return;
    if (ev.data.type === "track") {
      syncToken();
      chrome.runtime.sendMessage({ type: "track", container: ev.data.container, bl: ev.data.bl, by: ev.data.by, scac: ev.data.scac,
                                   prefilled: !!ev.data.prefilled, query: ev.data.query || null });
    }
  });
})();
