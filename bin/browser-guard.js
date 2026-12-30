/* browser-guard.js -- static, CSP-safe write-blocking & fault-injection preload.
 *
 * Suitable for Playwright `context.addInitScript` or CDP
 * `Page.addScriptToEvaluateOnNewDocument`. Uses zero dynamic code compilation.
 * Blocks mutating network calls (PUT, PATCH, DELETE, write POSTs, sendBeacon,
 * form POSTs) and cross-host egress by default unless allowlisted, records
 * activity and runtime/HTTP>=500 errors in `window.__smGuardLog`, and supports
 * static fault/latency mock rules via `__SM_BROWSER_GUARD_CONFIG__`.
 */
(function () {
  'use strict';

  var root = typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this);
  if (!root || root.__smBrowserGuardInstalled === true) {
    return;
  }

  var ObjDefineProperty = Object.defineProperty;
  var ObjGetOwnPropDesc = Object.getOwnPropertyDescriptor;
  var ObjHasOwn = Object.prototype.hasOwnProperty;
  var ReflectApply = typeof Reflect !== 'undefined' && Reflect.apply ? Reflect.apply : function (fn, ctx, args) {
    return Function.prototype.apply.call(fn, ctx, args);
  };
  var SafeArrayIsArray = Array.isArray;
  var SafeDateNow = Date.now;
  var SafePromise = typeof Promise !== 'undefined' ? Promise : null;
  var SafeURL = typeof URL !== 'undefined' ? URL : null;
  var SafeRegExp = RegExp;
  var SafeWeakMap = typeof WeakMap !== 'undefined' ? WeakMap : null;
  var SafeResponse = typeof Response !== 'undefined' ? Response : null;
  var SafeTypeError = TypeError;
  var RequestCtor = typeof Request === 'function' ? Request : null;
  var ReqUrlGetter = (RequestCtor && RequestCtor.prototype && ObjGetOwnPropDesc)
    ? (ObjGetOwnPropDesc(RequestCtor.prototype, 'url') || {}).get || null
    : null;
  var ReqMethodGetter = (RequestCtor && RequestCtor.prototype && ObjGetOwnPropDesc)
    ? (ObjGetOwnPropDesc(RequestCtor.prototype, 'method') || {}).get || null
    : null;
  var ElemGetAttr = (typeof Element === 'function' && Element.prototype && typeof Element.prototype.getAttribute === 'function')
    ? Element.prototype.getAttribute
    : null;
  var NodeBaseURIGetter = (typeof Node === 'function' && Node.prototype && ObjGetOwnPropDesc)
    ? (ObjGetOwnPropDesc(Node.prototype, 'baseURI') || {}).get || null
    : null;

  var rawCfg = (root.__SM_BROWSER_GUARD_CONFIG__ && typeof root.__SM_BROWSER_GUARD_CONFIG__ === 'object')
    ? root.__SM_BROWSER_GUARD_CONFIG__
    : {};
  try {
    delete root.__SM_BROWSER_GUARD_CONFIG__;
  } catch (_e) {}

  var MAX_LOG = 500;
  var blockedLog = [];
  var allowedLog = [];
  var errorLog = [];
  var faultLog = [];

  function pushBounded(arr, entry) {
    if (arr.length < MAX_LOG) {
      arr.push(entry);
    }
  }

  var localhostOnly = rawCfg.localhostOnly !== false;
  var allowedOrigins = [];
  if (SafeArrayIsArray(rawCfg.allowOrigins)) {
    for (var i = 0; i < rawCfg.allowOrigins.length; i += 1) {
      if (typeof rawCfg.allowOrigins[i] === 'string' && rawCfg.allowOrigins[i]) {
        allowedOrigins.push(rawCfg.allowOrigins[i].toLowerCase());
      }
    }
  }

  var allowReadPostRegexes = [];
  if (SafeArrayIsArray(rawCfg.allowReadPostPatterns)) {
    for (var j = 0; j < rawCfg.allowReadPostPatterns.length; j += 1) {
      var pat = rawCfg.allowReadPostPatterns[j];
      if (typeof pat === 'string' && pat.length > 0 && pat.length <= 256) {
        try {
          allowReadPostRegexes.push(new SafeRegExp(pat));
        } catch (reErr) {
          pushBounded(errorLog, { ts: SafeDateNow(), kind: 'invalid_guard_regex', pattern: pat, message: String(reErr) });
        }
      }
    }
  }

  var faultRules = [];
  if (SafeArrayIsArray(rawCfg.faultRules)) {
    for (var k = 0; k < rawCfg.faultRules.length; k += 1) {
      var fr = rawCfg.faultRules[k];
      if (fr && typeof fr === 'object' && typeof fr.urlPattern === 'string' && fr.urlPattern.length <= 256) {
        try {
          faultRules.push({
            rx: new SafeRegExp(fr.urlPattern),
            method: typeof fr.method === 'string' ? fr.method.toUpperCase() : '*',
            status: typeof fr.status === 'number' ? fr.status : 503,
            body: typeof fr.body === 'string' ? fr.body : '{"error":"injected_fault"}',
            headers: (fr.headers && typeof fr.headers === 'object') ? fr.headers : { 'content-type': 'application/json' },
            delayMs: (typeof fr.delayMs === 'number' && fr.delayMs > 0) ? Math.min(fr.delayMs, 30000) : 0
          });
        } catch (frErr) {
          pushBounded(errorLog, { ts: SafeDateNow(), kind: 'invalid_fault_regex', pattern: fr.urlPattern, message: String(frErr) });
        }
      }
    }
  }

  var guardLog = {
    blocked: blockedLog,
    allowed: allowedLog,
    errors: errorLog,
    faultsInjected: faultLog
  };

  function lockMethod(targetObj, propName, fn) {
    try {
      ObjDefineProperty(targetObj, propName, { value: fn, writable: false, configurable: false });
    } catch (_lockErr) {
      targetObj[propName] = fn;
    }
  }

  try {
    ObjDefineProperty(root, '__smBrowserGuardInstalled', {
      value: true,
      writable: false,
      configurable: false,
      enumerable: false
    });
    ObjDefineProperty(root, '__smGuardLog', {
      value: guardLog,
      writable: false,
      configurable: false,
      enumerable: true
    });
  } catch (_defErr) {
    root.__smBrowserGuardInstalled = true;
    root.__smGuardLog = guardLog;
  }

  var READ_METHODS = { GET: true, HEAD: true, OPTIONS: true };
  var LOOPBACK_HOSTS = { localhost: true, '127.0.0.1': true, '[::1]': true, '::1': true };
  var INIT_KEYS = [
    'headers', 'body', 'mode', 'credentials', 'cache', 'redirect',
    'referrer', 'referrerPolicy', 'integrity', 'keepalive', 'signal', 'priority'
  ];

  function getDocumentBaseURI(customNode) {
    if (customNode && typeof customNode === 'object') {
      if (NodeBaseURIGetter) {
        try {
          var nb = ReflectApply(NodeBaseURIGetter, customNode, []);
          if (typeof nb === 'string' && nb) {
            return nb;
          }
        } catch (_nbe) {}
      }
      if (typeof customNode.baseURI === 'string' && customNode.baseURI) {
        return customNode.baseURI;
      }
    }
    if (root.document && typeof root.document === 'object') {
      if (NodeBaseURIGetter) {
        try {
          var db = ReflectApply(NodeBaseURIGetter, root.document, []);
          if (typeof db === 'string' && db) {
            return db;
          }
        } catch (_dbe) {}
      }
      if (typeof root.document.baseURI === 'string' && root.document.baseURI) {
        return root.document.baseURI;
      }
    }
    if (root.location && typeof root.location.href === 'string' && root.location.href) {
      return root.location.href;
    }
    return 'http://localhost/';
  }

  function resolveUrl(rawUrl, customBase) {
    var str = String(rawUrl == null ? '' : rawUrl);
    var base = customBase || getDocumentBaseURI(null);
    if (!SafeURL) {
      return null;
    }
    try {
      var u = new SafeURL(str, base);
      var proto = u.protocol ? u.protocol.toLowerCase() : '';
      if (proto !== 'http:' && proto !== 'https:') {
        return null;
      }
      return {
        href: u.href,
        protocol: proto,
        origin: u.origin ? u.origin.toLowerCase() : '',
        hostname: u.hostname ? u.hostname.toLowerCase() : '',
        pathname: u.pathname || '/'
      };
    } catch (_uErr) {
      return null;
    }
  }

  function isHostAllowed(parsed) {
    if (!parsed || (parsed.protocol !== 'http:' && parsed.protocol !== 'https:')) {
      return false;
    }
    if (localhostOnly && LOOPBACK_HOSTS[parsed.hostname] === true) {
      return true;
    }
    for (var idx = 0; idx < allowedOrigins.length; idx += 1) {
      if (parsed.origin && parsed.origin === allowedOrigins[idx]) {
        return true;
      }
    }
    return false;
  }

  function isReadPostAllowed(parsed) {
    for (var idx = 0; idx < allowReadPostRegexes.length; idx += 1) {
      if (allowReadPostRegexes[idx].test(parsed.pathname) || allowReadPostRegexes[idx].test(parsed.href)) {
        return true;
      }
    }
    return false;
  }

  function evaluateRequest(transport, rawMethod, rawUrl, customBase) {
    var method = String(rawMethod || 'GET').trim().toUpperCase();
    var parsed = resolveUrl(rawUrl, customBase);
    if (!parsed) {
      var badEntry = { ts: SafeDateNow(), transport: transport, method: method, url: String(rawUrl), reason: 'disallowed_scheme_or_url' };
      pushBounded(blockedLog, badEntry);
      return { allow: false, reason: 'disallowed_scheme_or_url', parsed: null, method: method };
    }
    if (!isHostAllowed(parsed)) {
      var hostEntry = { ts: SafeDateNow(), transport: transport, method: method, url: parsed.href, reason: 'disallowed_host' };
      pushBounded(blockedLog, hostEntry);
      return { allow: false, reason: 'disallowed_host', parsed: parsed, method: method };
    }
    if (READ_METHODS[method] === true) {
      pushBounded(allowedLog, { ts: SafeDateNow(), transport: transport, method: method, url: parsed.href });
      return { allow: true, reason: 'read_method', parsed: parsed, method: method };
    }
    if (method === 'POST' && isReadPostAllowed(parsed)) {
      pushBounded(allowedLog, { ts: SafeDateNow(), transport: transport, method: method, url: parsed.href, reason: 'allowlisted_read_post' });
      return { allow: true, reason: 'allowlisted_read_post', parsed: parsed, method: method };
    }
    var writeEntry = { ts: SafeDateNow(), transport: transport, method: method, url: parsed.href, reason: 'mutating_method_blocked' };
    pushBounded(blockedLog, writeEntry);
    return { allow: false, reason: 'mutating_method_blocked', parsed: parsed, method: method };
  }

  function matchFaultRule(method, parsed) {
    if (!parsed) {
      return null;
    }
    for (var idx = 0; idx < faultRules.length; idx += 1) {
      var rule = faultRules[idx];
      if ((rule.method === '*' || rule.method === method) && (rule.rx.test(parsed.pathname) || rule.rx.test(parsed.href))) {
        return rule;
      }
    }
    return null;
  }

  function waitDelay(ms) {
    if (!SafePromise || ms <= 0 || typeof setTimeout !== 'function') {
      return SafePromise ? SafePromise.resolve() : null;
    }
    return new SafePromise(function (resolve) {
      setTimeout(resolve, ms);
    });
  }

  function snapshotFetchInit(init, effectiveMethod) {
    var safeInit = { method: effectiveMethod };
    if (init && typeof init === 'object') {
      for (var i = 0; i < INIT_KEYS.length; i += 1) {
        var key = INIT_KEYS[i];
        if (key in init) {
          var v = init[key];
          if (v !== undefined) {
            safeInit[key] = v;
          }
        }
      }
    }
    return safeInit;
  }

  // 1. Intercept fetch (pre-captured Request prototype getters; never trust shadowed Request .url)
  if (typeof root.fetch === 'function') {
    var origFetch = root.fetch;
    var guardedFetch = function (input, init) {
      var url = '';
      var method = 'GET';
      var isNativeReq = false;
      try {
        if (typeof input === 'string') {
          url = input;
        } else if (SafeURL && input instanceof SafeURL) {
          url = String(input.href);
        } else if (RequestCtor && input instanceof RequestCtor) {
          isNativeReq = true;
          url = ReqUrlGetter ? String(ReflectApply(ReqUrlGetter, input, [])) : String(input.url);
          var rm = ReqMethodGetter ? ReflectApply(ReqMethodGetter, input, []) : input.method;
          if (rm) {
            method = String(rm);
          }
        } else if (input && typeof input === 'object') {
          if (ObjHasOwn.call(input, 'url')) {
            var ownUrl = input.url;
            url = String(ownUrl == null ? '' : ownUrl);
          } else {
            url = String(input);
          }
          if (ObjHasOwn.call(input, 'method')) {
            var ownM = input.method;
            if (ownM) {
              method = String(ownM);
            }
          }
        } else if (input != null) {
          url = String(input);
        }

        if (init && typeof init === 'object') {
          var initMethodVal = init.method;
          if (initMethodVal) {
            method = String(initMethodVal);
          }
        }
      } catch (snapErr) {
        return SafePromise ? SafePromise.reject(snapErr) : (function () { throw snapErr; }());
      }

      var decision = evaluateRequest('fetch', method, url, null);
      if (!decision.allow) {
        var err = new SafeTypeError('Secondmate Browser Guard blocked ' + decision.method + ' ' + url + ' (' + decision.reason + ')');
        return SafePromise ? SafePromise.reject(err) : (function () { throw err; }());
      }

      var safeInit;
      try {
        safeInit = snapshotFetchInit(init, decision.method);
      } catch (initErr) {
        return SafePromise ? SafePromise.reject(initErr) : (function () { throw initErr; }());
      }

      var fault = matchFaultRule(decision.method, decision.parsed);
      if (fault) {
        pushBounded(faultLog, {
          ts: SafeDateNow(),
          transport: 'fetch',
          method: decision.method,
          url: decision.parsed.href,
          status: fault.status,
          delayMs: fault.delayMs
        });
        if (fault.status >= 500) {
          pushBounded(errorLog, {
            ts: SafeDateNow(),
            kind: 'http_5xx',
            transport: 'fetch_fault',
            status: fault.status,
            url: decision.parsed.href
          });
        }
        var makeResp = function () {
          if (SafeResponse) {
            return new SafeResponse(fault.body, { status: fault.status, headers: fault.headers });
          }
          return {
            ok: fault.status >= 200 && fault.status < 300,
            status: fault.status,
            text: function () { return SafePromise.resolve(fault.body); },
            json: function () { return SafePromise.resolve(JSON.parse(fault.body)); }
          };
        };
        var d = waitDelay(fault.delayMs);
        return d ? d.then(makeResp) : makeResp();
      }

      var forwardInput = decision.parsed.href;
      if (isNativeReq && RequestCtor) {
        try {
          forwardInput = new RequestCtor(decision.parsed.href, input);
        } catch (_rcErr) {
          forwardInput = decision.parsed.href;
        }
      }
      var p = ReflectApply(origFetch, root, [forwardInput, safeInit]);
      if (p && typeof p.then === 'function') {
        return p.then(function (resp) {
          if (resp && typeof resp.status === 'number' && resp.status >= 500) {
            pushBounded(errorLog, {
              ts: SafeDateNow(),
              kind: 'http_5xx',
              transport: 'fetch',
              status: resp.status,
              url: decision.parsed.href
            });
          }
          return resp;
        });
      }
      return p;
    };
    lockMethod(root, 'fetch', guardedFetch);
  }

  // 2. Intercept XMLHttpRequest via closure WeakMap (resolve against document.baseURI at open() and forward normalized href)
  if (typeof root.XMLHttpRequest === 'function' && root.XMLHttpRequest.prototype && SafeWeakMap) {
    var xhrState = new SafeWeakMap();
    var xhrProto = root.XMLHttpRequest.prototype;
    var origOpen = xhrProto.open;
    var origSend = xhrProto.send;

    var guardedXhrOpen = function (method, url) {
      var mStr = String(method == null ? 'GET' : method);
      var uStr = String(url == null ? '' : url);
      var resolvedAtOpen = resolveUrl(uStr, getDocumentBaseURI(null));
      var effectiveHref = resolvedAtOpen ? resolvedAtOpen.href : uStr;
      xhrState.set(this, { method: mStr, url: effectiveHref, validUrl: Boolean(resolvedAtOpen) });
      var forwardArgs = [mStr, resolvedAtOpen ? resolvedAtOpen.href : 'http://127.0.0.1:0/sm-blocked'];
      for (var aIdx = 2; aIdx < arguments.length; aIdx += 1) {
        forwardArgs.push(arguments[aIdx]);
      }
      return ReflectApply(origOpen, this, forwardArgs);
    };

    var guardedXhrSend = function () {
      var st = xhrState.get(this) || { method: 'GET', url: '', validUrl: false };
      var decision = st.validUrl
        ? evaluateRequest('xhr', st.method, st.url, 'http://localhost/')
        : evaluateRequest('xhr', st.method, 'invalid://blocked', 'http://localhost/');
      if (!decision.allow) {
        throw new SafeTypeError('Secondmate Browser Guard blocked XHR ' + decision.method + ' ' + st.url + ' (' + decision.reason + ')');
      }
      var self = this;
      if (typeof self.addEventListener === 'function') {
        self.addEventListener('loadend', function () {
          try {
            if (typeof self.status === 'number' && self.status >= 500) {
              pushBounded(errorLog, {
                ts: SafeDateNow(),
                kind: 'http_5xx',
                transport: 'xhr',
                status: self.status,
                url: decision.parsed.href
              });
            }
          } catch (_xe) {}
        });
      }
      return ReflectApply(origSend, this, arguments);
    };

    lockMethod(xhrProto, 'open', guardedXhrOpen);
    lockMethod(xhrProto, 'send', guardedXhrSend);
  }

  // 3. Intercept navigator.sendBeacon (resolve against document.baseURI, forward normalized href)
  if (root.navigator && typeof root.navigator.sendBeacon === 'function') {
    var origBeacon = root.navigator.sendBeacon;
    var guardedBeacon = function (url, data) {
      var uStr = String(url == null ? '' : url);
      var decision = evaluateRequest('sendBeacon', 'POST', uStr, getDocumentBaseURI(null));
      if (!decision.allow) {
        return false;
      }
      return ReflectApply(origBeacon, root.navigator, [decision.parsed.href, data]);
    };
    lockMethod(root.navigator, 'sendBeacon', guardedBeacon);
  }

  // 4. DOM-clobber-safe form attribute extraction + dialog method support + baseURI resolution
  function readAttrSafe(el, attrName, fallbackProp) {
    if (!el || typeof el !== 'object') {
      return '';
    }
    if (ElemGetAttr) {
      try {
        var rawAttr = ReflectApply(ElemGetAttr, el, [attrName]);
        if (typeof rawAttr === 'string' && rawAttr) {
          return rawAttr;
        }
      } catch (_ae) {}
    } else if (typeof el.getAttribute === 'function') {
      try {
        var ga = el.getAttribute(attrName);
        if (typeof ga === 'string' && ga) {
          return ga;
        }
      } catch (_ge) {}
    }
    var propVal = el[fallbackProp];
    return typeof propVal === 'string' ? propVal : '';
  }

  function extractFormTarget(form, submitter) {
    var fMethod = readAttrSafe(form, 'method', 'method') || 'GET';
    var fAction = readAttrSafe(form, 'action', 'action') || '';
    if (submitter && typeof submitter === 'object') {
      var subMethod = readAttrSafe(submitter, 'formmethod', 'formMethod');
      var subAction = readAttrSafe(submitter, 'formaction', 'formAction');
      if (subMethod) {
        fMethod = subMethod;
      }
      if (subAction) {
        fAction = subAction;
      }
    }
    return {
      method: String(fMethod).trim().toUpperCase(),
      action: String(fAction),
      baseURI: getDocumentBaseURI(form)
    };
  }

  if (typeof root.HTMLFormElement === 'function' && root.HTMLFormElement.prototype) {
    var formProto = root.HTMLFormElement.prototype;
    if (typeof formProto.submit === 'function') {
      var origFormSubmit = formProto.submit;
      var guardedFormSubmit = function () {
        var ft = extractFormTarget(this, null);
        if (ft.method === 'DIALOG') {
          return ReflectApply(origFormSubmit, this, arguments);
        }
        var decision = evaluateRequest('form', ft.method, ft.action, ft.baseURI);
        if (!decision.allow) {
          throw new SafeTypeError('Secondmate Browser Guard blocked form ' + decision.method + ' (' + decision.reason + ')');
        }
        return ReflectApply(origFormSubmit, this, arguments);
      };
      lockMethod(formProto, 'submit', guardedFormSubmit);
    }
    if (typeof formProto.requestSubmit === 'function') {
      var origReqSubmit = formProto.requestSubmit;
      var guardedReqSubmit = function (submitter) {
        var ft = extractFormTarget(this, submitter);
        if (ft.method === 'DIALOG') {
          return ReflectApply(origReqSubmit, this, arguments);
        }
        var decision = evaluateRequest('form', ft.method, ft.action, ft.baseURI);
        if (!decision.allow) {
          throw new SafeTypeError('Secondmate Browser Guard blocked form requestSubmit ' + decision.method + ' (' + decision.reason + ')');
        }
        return ReflectApply(origReqSubmit, this, arguments);
      };
      lockMethod(formProto, 'requestSubmit', guardedReqSubmit);
    }
  }

  if (typeof root.addEventListener === 'function') {
    root.addEventListener('submit', function (ev) {
      var form = ev && ev.target;
      if (!form) {
        return;
      }
      var ft = extractFormTarget(form, ev.submitter || null);
      if (ft.method === 'DIALOG') {
        return;
      }
      var decision = evaluateRequest('form', ft.method, ft.action, ft.baseURI);
      if (!decision.allow && typeof ev.preventDefault === 'function') {
        ev.preventDefault();
      }
    }, true);

    // 5. Runtime error & unhandledrejection telemetry
    root.addEventListener('error', function (ev) {
      pushBounded(errorLog, {
        ts: SafeDateNow(),
        kind: 'uncaught_error',
        message: ev && ev.message ? String(ev.message).slice(0, 500) : 'Error'
      });
    });
    root.addEventListener('unhandledrejection', function (ev) {
      var reason = ev && ev.reason != null ? String(ev.reason).slice(0, 500) : 'UnhandledRejection';
      pushBounded(errorLog, { ts: SafeDateNow(), kind: 'unhandledrejection', message: reason });
    });
  }

  // 6. console.error capture
  if (root.console && typeof root.console.error === 'function') {
    var origConsoleError = root.console.error;
    root.console.error = function () {
      var parts = [];
      for (var cIdx = 0; cIdx < arguments.length && cIdx < 5; cIdx += 1) {
        parts.push(String(arguments[cIdx]).slice(0, 200));
      }
      pushBounded(errorLog, { ts: SafeDateNow(), kind: 'console_error', message: parts.join(' ') });
      return ReflectApply(origConsoleError, root.console, arguments);
    };
  }
}());
