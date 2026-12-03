/* bellhaven-sync project page: progressive enhancement only. */
(function () {
  "use strict";
  var reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };

  /* ---------------------------------------------------------- matcher port
     Simplified port of matcher.py score_pair(): same normalizers, weights, floors, cap.
     ratio() ports difflib.SequenceMatcher.ratio on sorted tokens (the code's default). */
  var ABBR = {street:"st",str:"st",avenue:"ave",av:"ave",avn:"ave",road:"rd",boulevard:"blvd",blv:"blvd",drive:"dr",drv:"dr",lane:"ln",court:"ct",place:"pl",parkway:"pkwy",pky:"pkwy",highway:"hwy",hiway:"hwy",hwy:"hwy",circle:"cir",terrace:"ter",turnpike:"tpke",route:"rte",rt:"rte",square:"sq",expressway:"expy",freeway:"fwy",trail:"trl",mount:"mt",saint:"st",fort:"ft",center:"ctr",centre:"ctr",north:"n",south:"s",east:"e",west:"w",northeast:"ne",northwest:"nw",southeast:"se",southwest:"sw"};
  var UNIT = ["suite","ste","unit","apt","apartment","#","no","bldg","building","fl","floor","rm","room","dept","lot","spc","space","trlr"];
  var ORD = {first:"1st",second:"2nd",third:"3rd",fourth:"4th",fifth:"5th",sixth:"6th",seventh:"7th",eighth:"8th",ninth:"9th",tenth:"10th",eleventh:"11th",twelfth:"12th"};
  var STOP = ["senior","living","of","the","at","by","and","community","communities","assisted","memory","care","residence","residences","llc","inc","a","formerly","fka"];
  var BRANDT = ["bellhaven","bell","haven","brightview","evergreen","legacy"];
  var W = {address:.45, zip:.2, name:.25, phone:.05, website:.05};
  var MATCH_T = .72, AMBIG_LO = .5, AMBIG_HI = .65;

  function words(s) { return s.split(/\s+/).filter(Boolean); }
  function normAddress(a) {
    a = String(a || "").toLowerCase().replace(/#/g, " # ").replace(/['’]/g, "").replace(/[.,;:()\-\/]/g, " ");
    var out = [], skip = false;
    words(a).forEach(function (t) {
      if (skip) { skip = false; return; }
      if (UNIT.indexOf(t) >= 0 && out.length) { skip = true; return; }
      t = ORD[t] || t; out.push(ABBR[t] || t);
    });
    return out.join(" ");
  }
  function normZip(z) { var m = String(z || "").match(/\d{5}/); return m ? m[0] : ""; }
  function normCity(c) {
    return words(String(c || "").toLowerCase().replace(/[.,'’]/g, ""))
      .map(function (t) { return ["saint","mount","fort"].indexOf(t) >= 0 ? ABBR[t] : t; }).join(" ");
  }
  function normName(n) {
    n = String(n || "").toLowerCase().replace(/&/g, " and ").replace(/['’]/g, "").replace(/[^a-z0-9 ]/g, " ");
    return words(n).filter(function (t) { return STOP.indexOf(t) < 0 && BRANDT.indexOf(t) < 0; }).join(" ");
  }
  function normPhone(p) { var d = String(p || "").replace(/\D/g, ""); return d.length >= 10 ? d.slice(-10) : ""; }
  function streetNo(a) { var m = (a || "").match(/^\s*(\d+)/); return m ? m[1] : ""; }

  // difflib.SequenceMatcher(None, a, b).ratio() (no autojunk effect below 200 chars)
  function longest(a, b2j, alo, ahi, blo, bhi) {
    var bi = alo, bj = blo, k = 0, len = {};
    for (var i = alo; i < ahi; i++) {
      var nl = {}, js = b2j[a[i]] || [];
      for (var x = 0; x < js.length; x++) {
        var j = js[x]; if (j < blo) continue; if (j >= bhi) break;
        var kk = nl[j] = (len[j - 1] || 0) + 1;
        if (kk > k) { bi = i - kk + 1; bj = j - kk + 1; k = kk; }
      }
      len = nl;
    }
    return [bi, bj, k];
  }
  function seqRatio(a, b) {
    if (!a.length && !b.length) return 1;
    var b2j = {};
    for (var j = 0; j < b.length; j++) (b2j[b[j]] = b2j[b[j]] || []).push(j);
    var q = [[0, a.length, 0, b.length]], m = 0;
    while (q.length) {
      var r = q.pop(), t = longest(a, b2j, r[0], r[1], r[2], r[3]), k = t[2];
      if (k) {
        m += k;
        if (r[0] < t[0] && r[2] < t[1]) q.push([r[0], t[0], r[2], t[1]]);
        if (t[0] + k < r[1] && t[1] + k < r[3]) q.push([t[0] + k, r[1], t[1] + k, r[3]]);
      }
    }
    return 2 * m / (a.length + b.length);
  }
  function ratio(a, b) { return seqRatio(words(a).sort().join(" "), words(b).sort().join(" ")); }

  function webEq(lu, au) {
    lu = (lu || "").toLowerCase().replace(/\/+$/, ""); au = (au || "").toLowerCase().replace(/\/+$/, "");
    if (!lu || !au) return false;
    var s = function (u) { return u.replace(/^https?:\/\//, ""); };
    return s(lu).replace(/^www\./, "") === s(au).replace(/^www\./, "") && s(lu).indexOf("/") >= 0;
  }

  function score(L, A) {
    var la = normAddress(L.address), aa = normAddress(A.address), lz = normZip(L.zip), az = normZip(A.zip);
    var addr = la && aa ? ratio(la, aa) : 0, notes = [];
    var ls = streetNo(la), as = streetNo(aa), numMis = !!(ls && as && ls !== as);
    if (numMis) { addr *= .5; notes.push("Street numbers differ (" + ls + " vs " + as + "), so the address signal is halved."); }
    var zipEq = !!lz && lz === az, cityEq = !!L.city && normCity(L.city) === normCity(A.city);
    var ln = normName(L.name), an = normName(A.name), name = ln && an ? ratio(ln, an) : 0;
    var lp = normPhone(L.phone), phone = lp && lp === normPhone(A.phone) ? 1 : 0;
    var web = webEq(L.url, A.url) ? 1 : 0;
    var campus = addr >= .9 && !!(ln && an) && name < .35 && !(phone || web);
    if (ln !== an && ln && an) notes.push("Names compared without brand and generic words: '" + ln + "' vs '" + an + "'.");
    var bd = {address: W.address * addr, zip: W.zip * (zipEq ? 1 : 0), name: W.name * name, phone: W.phone * phone, website: W.website * web};
    var total = bd.address + bd.zip + bd.name + bd.phone + bd.website, weighted = total, rule = "weighted sum", kind = "";
    function floor(v, why) { if (v > total) { total = v; rule = why; kind = "fl"; } }
    if (addr >= .9 && zipEq) floor(.85 + .1 * name, "Floor: same street address and ZIP");
    else if (addr >= .95 && ((lz.slice(0, 3) && lz.slice(0, 3) === az.slice(0, 3)) || cityEq)) floor(.75 + .1 * name, "Floor: same street address, ZIP differs");
    if (numMis && ln && ln === an && cityEq && zipEq) floor(.8, "Floor: same name, city and ZIP, only the street number changed");
    if (phone || web) floor(.75 + .2 * addr, "Floor: identical phone or location URL");
    if (campus && total >= AMBIG_HI) { total = AMBIG_HI; rule = "Cap: same address but a different facility name (possible campus sibling)"; kind = "cap"; }
    total = Math.round(Math.min(total, 1) * 1000) / 1000;
    return {total: total, weighted: weighted, rule: rule, ruleKind: kind, addr: addr, zip: zipEq ? 1 : 0, name: name, phone: phone, web: web,
      bd: bd, notes: notes, campus: campus, la: la, aa: aa, ln: ln, an: an, cityEq: cityEq, zipEq: zipEq};
  }
  window.bhScore = score; // exposed for verification

  /* ---------------------------------------------------------- playground */
  var PRESETS = {
    exact: [{name:"Bellhaven of Maplewood",address:"210 Orchard Lane",city:"Maplewood",zip:"44280",phone:"(614) 250-9447",url:""},
            {name:"Bellhaven of Maplewood",address:"210 Orchard Ln.",city:"Maplewood",zip:"44280-0001",phone:"614.250.9447",url:""}, "ACC-2001"],
    rebrand: [{name:"Bellhaven Shores of Erie",address:"4930 W Lake Rd",city:"Erie",zip:"16505",phone:"(614) 792-9343",url:""},
              {name:"Lakeview Shores of Erie",address:"4930 West Lake Road",city:"Erie",zip:"16505",phone:"",url:""}, "ACC-2010"],
    granville: [{name:"Bellhaven of Granville",address:"1500 Newark Granville Rd",city:"Granville",zip:"43023",phone:"(740) 587-2200",url:""},
                {name:"Bellhaven of Granville",address:"1450 Newark Granville Rd",city:"Granville",zip:"43023",phone:"",url:""}, "ACC-2011"],
    campus: [{name:"Bellhaven of Canton",address:"2300 Whipple Ave NW",city:"Canton",zip:"44708",phone:"",url:""},
             {name:"Whipple Rehab Pavilion",address:"2300 Whipple Ave NW",city:"Canton",zip:"44708",phone:"",url:""}, "a sibling account"],
    weak: [{name:"Bellhaven of Zanesville",address:"3100 Maple Ave",city:"Zanesville",zip:"43701",phone:"",url:""},
           {name:"Zanesville Care Center",address:"3300 Maple Ave",city:"Zanesville",zip:"43701",phone:"",url:""}, "ACC-2050"]
  };
  var form = $("#pairForm"), acct = "ACC-2011";
  var F = ["name","address","city","zip","phone","url"];
  function read(p) { var o = {}; F.forEach(function (f) { o[f] = form.elements[p + "_" + f].value; }); return o; }
  function diffFields(L, A) {
    var d = [];
    if (L.name && L.name.toLowerCase().replace(/[^a-z0-9]/g, "") !== A.name.toLowerCase().replace(/[^a-z0-9]/g, "")) d.push("name");
    if (L.address && normAddress(L.address) !== normAddress(A.address)) d.push("street");
    if (L.city && normCity(L.city) !== normCity(A.city)) d.push("city");
    if (normZip(L.zip) && normZip(L.zip) !== normZip(A.zip)) d.push("zip");
    return d;
  }
  function arcPath(v0, v1) {
    var p = function (v) { var a = Math.PI * (1 - v); return (160 + 130 * Math.cos(a)).toFixed(1) + " " + (160 - 130 * Math.sin(a)).toFixed(1); };
    return "M" + p(v0) + " A130 130 0 0 1 " + p(v1);
  }
  function tickAt(id, v) {
    var a = Math.PI * (1 - v), t = $(id);
    t.setAttribute("x", (160 + 104 * Math.cos(a)).toFixed(1)); t.setAttribute("y", (164 - 104 * Math.sin(a)).toFixed(1));
  }
  var f3 = function (x) { return x.toFixed(3); };
  function render() {
    var L = read("l"), A = read("a"), s = score(L, A);
    var raw = [s.addr, s.zip, s.name, s.phone, s.web], pts = [s.bd.address, s.bd.zip, s.bd.name, s.bd.phone, s.bd.website];
    var bars = $$("#sig .bar2 i"), nums = $$("#sig .num:not(.w):not(.hd)");
    bars.forEach(function (b, i) { b.style.width = (raw[i] * 100).toFixed(1) + "%"; b.parentNode.title = "raw " + raw[i].toFixed(3); });
    pts.forEach(function (p, i) { nums[i].textContent = f3(p); });
    nums[5].textContent = f3(s.weighted);
    var r = $("#rule");
    r.className = "rule " + s.ruleKind;
    r.textContent = s.ruleKind ? s.rule + " → " + s.total.toFixed(2) : "No floor or cap applies: the score is the weighted sum.";
    $("#notes").textContent = s.notes.join(" ") || "Address, ZIP and name compared after normalization.";
    $("#needle").style.transform = "rotate(" + (180 * s.total) + "deg)";
    $("#gval").textContent = s.total.toFixed(2);
    var k = $("#kout"), e = $("#kexp"), tags;
    if (s.total >= MATCH_T) {
      var d = diffFields(L, A);
      tags = '<span class="tag ok">match</span>' + (d.length ? '<span class="tag site">field_fix: ' + d.join(", ") + "</span>" : '<span class="tag ok">confident_match</span>');
      e.textContent = "At or above 0.72: " + acct + " is kept" + (d.length ? " and updated to the website's " + d.join(", ") + "." : "; nothing to change.") + " Under the wrong parent it would be a reparent instead.";
    } else if (s.total >= AMBIG_LO) {
      tags = '<span class="tag ok">new_account</span><span class="tag hold">needs_review</span>';
      e.textContent = "In the review band: a new account is proposed and " + acct + " is flagged, so a person picks.";
    } else {
      tags = '<span class="tag ok">new_account</span>';
      e.textContent = "Below 0.50: not the same community. The location gets a new account.";
    }
    k.innerHTML = tags;
  }
  if (form) {
    $("#bandR").setAttribute("d", arcPath(AMBIG_LO, MATCH_T));
    $("#bandM").setAttribute("d", arcPath(MATCH_T, 1));
    tickAt("#t50", AMBIG_LO); tickAt("#t72", MATCH_T);
    form.addEventListener("input", function () {
      $$(".presets button").forEach(function (b) { b.setAttribute("aria-pressed", "false"); });
      acct = "the account"; render();
    });
    $$(".presets button").forEach(function (b) {
      b.addEventListener("click", function () {
        var p = PRESETS[b.dataset.p];
        F.forEach(function (f) { form.elements["l_" + f].value = p[0][f]; form.elements["a_" + f].value = p[1][f]; });
        acct = p[2];
        $$(".presets button").forEach(function (x) { x.setAttribute("aria-pressed", String(x === b)); });
        render();
      });
    });
    render();
  }

  /* ---------------------------------------------------------- CHOW simulator */
  var money = function (v) { var n = parseFloat(String(v || 0).replace(/[$,]/g, "")); return isFinite(n) ? n : 0; };
  var usd = function (n) { return "$" + n.toLocaleString("en-US", {minimumFractionDigits: n % 1 ? 2 : 0, maximumFractionDigits: 2}); };
  function chow() {
    var rev = money($("#revN").value), ar = money($("#arN").value), yes = rev > 0 && ar > 0, fl = $("#flow");
    fl.classList.remove("yes", "no"); void fl.offsetWidth; fl.classList.add(yes ? "yes" : "no");
    $("#fRev").textContent = "revenue " + usd(rev) + (rev > 0 ? " > 0" : " = 0");
    $("#fAr").textContent = "and AR " + usd(ar) + (ar > 0 ? " > 0 ?" : " = 0 ?");
    $("#fAns").textContent = yes ? "yes" : "no";
    $("#chowVerdict").textContent = yes ? "CHOW: create new, keep old" : "Re-parent in place";
    $("#chowAct").textContent = yes
      ? 'create  ref new1\n  name: "Amberly Manor"\n  parent_id: "ACC-1000"\n  status: "Active"\nupdate ACC-2020\n  chow_current_account: "$ref:new1"   (nothing else)'
      : 'update ACC-2020\n  parent_id: "ACC-1000"\n  note: "Reparented from ACC-1002 to\n         Bellhaven parent ACC-1000 …"';
  }
  function sync(src, dst) { dst.value = src.value; chow(); }
  if ($("#flow")) {
    var rR = $("#revR"), rN = $("#revN"), aR = $("#arR"), aN = $("#arN");
    rR.addEventListener("input", function () { sync(rR, rN); });
    aR.addEventListener("input", function () { sync(aR, aN); });
    rN.addEventListener("input", function () { rR.value = money(rN.value); chow(); });
    aN.addEventListener("input", function () { aR.value = money(aN.value); chow(); });
    $$("#chowCtl .quick button").forEach(function (b) {
      b.addEventListener("click", function () { rN.value = b.dataset.rev; aN.value = b.dataset.ar; rR.value = b.dataset.rev; aR.value = b.dataset.ar; chow(); });
    });
    chow();
  }

  /* ---------------------------------------------------------- idempotency demo */
  var idem = $("#idem");
  if (idem) {
    var lanes = $$(".lane", idem), timers = [];
    var items = $$(".lane li", idem), zero = $(".zero", idem);
    var reset = function () { timers.forEach(clearTimeout); timers = []; items.forEach(function (li) { li.classList.remove("shown"); }); zero.classList.remove("shown"); lanes.forEach(function (l) { l.classList.remove("on"); }); };
    var at = function (ms, fn) { timers.push(setTimeout(fn, reduce ? 0 : ms)); };
    var play = function () {
      reset();
      [0, 1, 2].forEach(function (n) {
        at(n * 1600, function () {
          lanes.forEach(function (l, i) { l.classList.toggle("on", i === n); });
          $$("li", lanes[n]).forEach(function (li, j) { at(j * 220, function () { li.classList.add("shown"); }); });
          if (n === 2) at(250, function () { zero.classList.add("shown"); });
        });
      });
    };
    $("#idemPlay").addEventListener("click", play);
    reset();
    once(idem, play);
  }

  /* ---------------------------------------------------------- scroll machinery */
  function once(el, fn) {
    if (!("IntersectionObserver" in window)) return fn();
    var io = new IntersectionObserver(function (es) { if (es[0].isIntersecting) { io.disconnect(); fn(); } }, {threshold: .35});
    io.observe(el);
  }
  // section reveal
  if ("IntersectionObserver" in window) {
    var rio = new IntersectionObserver(function (es) { es.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add("in"); rio.unobserve(e.target); } }); }, {rootMargin: "0px 0px -8% 0px"});
    $$(".rv").forEach(function (el) { rio.observe(el); });
  } else $$(".rv").forEach(function (el) { el.classList.add("in"); });

  // pipeline story: the stage nearest the viewport's middle is active
  var stages = $$(".stage"), rail = $$(".rail li"), navs = $$(".bar nav a"), bar = $("#bar");
  var secs = navs.map(function (a) { return $(a.getAttribute("href")); });
  function onScroll() {
    var mid = innerHeight * .5, act = -1;
    stages.forEach(function (s, i) { if (s.getBoundingClientRect().top < mid) act = i; });
    if (act < 0 && stages.length) act = 0;
    stages.forEach(function (s, i) { s.classList.toggle("on", i === act); });
    rail.forEach(function (r, i) { r.classList.toggle("on", i === act); r.classList.toggle("done", i <= act); });
    var h = document.documentElement, p = h.scrollTop / Math.max(1, h.scrollHeight - innerHeight);
    bar.style.setProperty("--p", p.toFixed(4));
    bar.classList.toggle("stuck", h.scrollTop > 10);
    var cur = -1;
    secs.forEach(function (s, i) { if (s && s.getBoundingClientRect().top < 120) cur = i; });
    navs.forEach(function (a, i) { if (i === cur) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current"); a.classList.toggle("on", i === cur); });
  }
  var ticking = false;
  addEventListener("scroll", function () { if (!ticking) { ticking = true; requestAnimationFrame(function () { ticking = false; onScroll(); }); } }, {passive: true});
  addEventListener("resize", onScroll);
  onScroll();

  // count-up stats
  var stats = $$("[data-count]");
  if (!reduce && stats.length) {
    stats.forEach(function (el) { el.textContent = "0"; });
    once($(".stats"), function () {
      var t0 = performance.now();
      (function step(t) {
        var k = Math.min(1, (t - t0) / 1400), e = 1 - Math.pow(1 - k, 3);
        stats.forEach(function (el) { el.textContent = Math.round(e * +el.dataset.count); });
        if (k < 1) requestAnimationFrame(step);
      })(t0);
    });
  }
})();
