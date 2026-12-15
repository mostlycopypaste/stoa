/*
 * Consent-gated Google Analytics 4 for stoa.
 *
 * The server only includes this file when GA_MEASUREMENT_ID is configured
 * (<script src="/static/js/ga-consent.js" defer data-ga-id="G-...">).
 *
 * Guarantees:
 *   - No googletagmanager/google-analytics network request and no GA cookie
 *     is created before the visitor explicitly clicks "Accept".
 *   - "Reject" and "Accept" are equally available; the choice is persisted
 *     for one year in a first-party cookie `stoa_ga_consent`.
 *   - Withdrawing consent (via the "Cookie settings" chip) sets the official
 *     ga-disable flag, unloads gtag, deletes any GA cookies, and re-shows the
 *     banner. Leaving without answering also keeps GA off.
 *
 * CSP note: everything is done from this self-hosted file — no inline script,
 * no eval. The banner stylesheet is an injected <style> (allowed by style-src
 * 'unsafe-inline'). No ad/doubleclick endpoints are contacted.
 */
(function () {
  "use strict";

  var CONSENT_COOKIE = "stoa_ga_consent";
  var CONSENT_MAX_AGE_SECONDS = 60 * 60 * 24 * 365; // 1 year

  var scriptTag = document.querySelector("script[data-ga-id]");
  if (!scriptTag) {
    return;
  }
  var measurementId = scriptTag.getAttribute("data-ga-id");
  if (!measurementId || !/^G-[A-Z0-9]+$/i.test(measurementId)) {
    return;
  }

  function readConsent() {
    var parts = document.cookie.split(";");
    for (var i = 0; i < parts.length; i++) {
      var pair = parts[i].trim().split("=");
      if (pair[0] === CONSENT_COOKIE) {
        return pair[1];
      }
    }
    return null;
  }

  function writeConsent(value) {
    var parts = [
      CONSENT_COOKIE + "=" + value,
      "path=/",
      "samesite=lax",
      "max-age=" + CONSENT_MAX_AGE_SECONDS,
    ];
    if (window.location.protocol === "https:") {
      parts.push("secure");
    }
    document.cookie = parts.join(";");
  }

  function clearConsentCookie() {
    var secure = window.location.protocol === "https:" ? ";secure" : "";
    document.cookie =
      CONSENT_COOKIE +
      "=;path=/;samesite=lax;expires=Thu, 01 Jan 1970 00:00:00 GMT" +
      secure;
  }

  function deleteGaCookies() {
    if (!document.cookie) {
      return;
    }
    var names = document.cookie.split(";");
    for (var i = 0; i < names.length; i++) {
      var name = names[i].split("=")[0].trim();
      // GA4 first-party cookies are _ga and _ga_<container-id>.
      if (name === "_ga" || name.indexOf("_ga_") === 0) {
        document.cookie =
          name + "=;path=/;expires=Thu, 01 Jan 1970 00:00:00 GMT";
      }
    }
  }

  function gaDisableFlag() {
    return "ga-disable-" + measurementId;
  }

  function unloadGtag() {
    // Official opt-out switch: blocks config and any subsequent hit.
    window[gaDisableFlag()] = true;
    var hosts = ["https://www.googletagmanager.com/gtag/js"];
    var scripts = document.querySelectorAll("script[src]");
    for (var i = 0; i < scripts.length; i++) {
      var src = scripts[i].getAttribute("src") || "";
      for (var j = 0; j < hosts.length; j++) {
        if (src.indexOf(hosts[j]) === 0) {
          scripts[i].parentNode.removeChild(scripts[i]);
        }
      }
    }
  }

  function loadGtag() {
    var s = document.createElement("script");
    s.async = true;
    s.src =
      "https://www.googletagmanager.com/gtag/js?id=" +
      encodeURIComponent(measurementId);
    document.head.appendChild(s);

    window[gaDisableFlag()] = false;
    window.dataLayer = window.dataLayer || [];
    function gtag() {
      window.dataLayer.push(arguments);
    }
    window.gtag = gtag;
    gtag("js", new Date());
    gtag("config", measurementId);
  }

  var bannerStyle = null;

  function ensureStyle() {
    if (bannerStyle) {
      return;
    }
    var style = document.createElement("style");
    style.textContent =
      ".stoa-consent{position:fixed;left:0;right:0;bottom:0;z-index:9999;" +
      "background:#1c1917;color:#f5f5f4;padding:12px 16px;border-top:1px solid #44403c;" +
      "font:14px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;}" +
      ".stoa-consent__inner{max-width:800px;margin:0 auto;display:flex;" +
      "flex-wrap:wrap;gap:12px;align-items:center;}" +
      ".stoa-consent__text{flex:1 1 320px;margin:0;}" +
      ".stoa-consent__actions{display:flex;gap:10px;}" +
      ".stoa-consent button{font:inherit;padding:8px 18px;border-radius:4px;cursor:pointer;}" +
      ".stoa-consent--accept{background:#e8f4fd;color:#0c3760;border:1px solid #0c3760;}" +
      ".stoa-consent--accept:hover{background:#d3e8f9;}" +
      ".stoa-consent--reject{background:transparent;color:#f5f5f4;border:1px solid #a8a29e;}" +
      ".stoa-consent--reject:hover{background:#292524;}" +
      ".stoa-consent-chip{position:fixed;left:12px;bottom:12px;z-index:9998;" +
      "background:#1c1917;color:#e5dcd3;border:1px solid #44403c;border-radius:4px;" +
      "padding:6px 12px;font:inherit;font-size:12px;cursor:pointer;}";
    document.head.appendChild(style);
    bannerStyle = style;
  }

  function showChip() {
    ensureStyle();
    removeElement("stoa-consent-chip");
    var chip = document.createElement("button");
    chip.id = "stoa-consent-chip";
    chip.type = "button";
    chip.className = "stoa-consent-chip";
    chip.textContent = "Cookie settings";
    chip.addEventListener("click", function () {
      // Withdraw consent immediately, then let the visitor choose again.
      window[gaDisableFlag()] = true;
      unloadGtag();
      deleteGaCookies();
      clearConsentCookie();
      removeElement("stoa-consent");
      showBanner(true);
    });
    document.body.appendChild(chip);
  }

  function removeElement(id) {
    var el = document.getElementById(id);
    if (el && el.parentNode) {
      el.parentNode.removeChild(el);
    }
  }

  function showBanner(isReopen) {
    ensureStyle();
    var banner = document.createElement("div");
    banner.id = "stoa-consent";
    banner.className = "stoa-consent";
    banner.setAttribute("role", "region");
    banner.setAttribute("aria-label", "Cookie consent");

    var text = document.createElement("p");
    text.className = "stoa-consent__text";
    var message =
      "We use Google Analytics to understand site usage. Nothing is sent and " +
      "no analytics cookies are set unless you accept. ";
    if (isReopen) {
      message += "Analytics is currently disabled. You can change your choice now. ";
    }
    message += "Your choice is remembered for one year and can be changed anytime via the “Cookie settings” button.";
    text.textContent = message + " See the GA privacy terms at policies.google.com/technologies/partner-sites.";

    var actions = document.createElement("div");
    actions.className = "stoa-consent__actions";

    var accept = document.createElement("button");
    accept.type = "button";
    accept.className = "stoa-consent--accept";
    accept.textContent = "Accept analytics";
    accept.addEventListener("click", function () {
      writeConsent("granted");
      hideBanner();
      loadGtag();
      showChip();
    });

    var reject = document.createElement("button");
    reject.type = "button";
    reject.className = "stoa-consent--reject";
    reject.textContent = "Reject";
    reject.addEventListener("click", function () {
      writeConsent("denied");
      hideBanner();
      window[gaDisableFlag()] = true;
      showChip();
    });

    actions.appendChild(accept);
    actions.appendChild(reject);
    banner.appendChild(text);
    banner.appendChild(actions);
    document.body.appendChild(banner);
    accept.focus();
  }

  function hideBanner() {
    removeElement("stoa-consent");
  }

  var consent = readConsent();
  if (consent === "granted") {
    loadGtag();
    showChip();
  } else if (consent === "denied") {
    window[gaDisableFlag()] = true;
    showChip();
  } else {
    // No stored choice: default-deny until an explicit decision.
    showBanner(false);
  }
})();
