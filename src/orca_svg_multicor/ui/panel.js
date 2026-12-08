/* SVG Multicolor page. Talks to the plugin through the bridge OrcaSlicer injects:
     page -> plugin: window.orca.postMessage({action: ...})
     plugin -> page: window.orca.onMessage(callback) receives {type: ...}
   Language and theme are OrcaSlicer's; defaults live in the plugin's Config tab.
   No external resources: the page must work offline inside OrcaSlicer. */
(function () {
  'use strict';

  var BOOT = window.SVGM_BOOT || {};
  var S = {
    lang: BOOT.lang || 'en',
    cat: BOOT.catalog || {},
    mode: BOOT.mode || 'page',
    settings: {},
    filaments: [],
    filSig: null,
    svg: '',
    analysis: null,
    rows: {},            // per color: {name, nameEdited, filament, filEdited, enabled, suggested}
    busy: null,
    quiet: false,
    pendingAnalyze: null,
    view: 'auto',        // auto = on the object when there is a surface, else the result
    target: 'plate',
    plate: null,
    plateApply: false,
    plateReadAt: 0,
    faces: null,         // {project, object_id, mtime, list, chosen}
    frame: { ox: 0, oy: 0 },   // the design's center on the face, mm (not saved)
    wiz: { open: false, page: 0 }, // the assistant
    hiddenLayers: [],          // keys of the file's layers left out (not saved)
    presetLayers: null,        // {lh, h1} of the printer profile in use
    faceWant: null,      // the surface the user picked, found again after a new save
    facesApply: false,
    pendingFaces: null,
    lastDone: null,
    status: { key: 'status.ready', params: null, cls: '', raw: null }
  };
  var LIMIT = 64 * 1024 * 1024;
  var REANALYZE = ['size_mode', 'size_mm', 'max_colors', 'merge_tolerance', 'include_strokes', 'mirror',
                   'precision_mm', 'min_area_mm2', 'min_detail_mm', 'base_thickness_mm',
                   'base_margin_mm', 'base_shape', 'outline_mm', 'outline_filament'];
  var PLACEMENT = ['rotation', 'apply_width_mm', 'apply_height_mm', 'fit'];
  // how far past the face a design may go: covering it and this much more (engine.OVERSIZE)
  var OVERSIZE = 1.25;

  function $(id) { return document.getElementById(id); }
  function each(sel, fn) { Array.prototype.forEach.call(document.querySelectorAll(sel), fn); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function basename(p) { return String(p || '').split(/[\\/]/).pop(); }
  function num(v, d) { var n = parseFloat(v); return isFinite(n) ? n : d; }
  function fmt(n, d) {
    return Number(n).toLocaleString(S.lang.replace('_', '-'), { maximumFractionDigits: d == null ? 1 : d });
  }

  /* ------------------------------------------------------------ i18n */
  function t(key, params) {
    var s = S.cat[key];
    if (typeof s !== 'string' || !s) s = key;
    if (params) {
      s = s.replace(/\{(\w+)\}/g, function (m, k) {
        return Object.prototype.hasOwnProperty.call(params, k) ? String(params[k]) : m;
      });
    }
    return s;
  }

  function applyI18n() {
    document.documentElement.lang = S.lang.replace('_', '-');
    each('[data-i18n]', function (e) { e.textContent = t(e.getAttribute('data-i18n')); });
    each('[data-i18n-ph]', function (e) { e.placeholder = t(e.getAttribute('data-i18n-ph')); });
    each('[data-i18n-title]', function (e) { e.title = t(e.getAttribute('data-i18n-title')); });
    each('[data-i18n-aria]', function (e) { e.setAttribute('aria-label', t(e.getAttribute('data-i18n-aria'))); });
    $('preview_result').title = $('preview_place').title = t('pop.hint');
    renderSvgLine();
    renderStatus();
    renderBaseFilament();
    renderColors();
    renderPlate();
    renderFaces();
    updateTarget();
    renderAnalysisInfo();
    updateMergeOut();
    updateLayers();
    renderQueue();
  }

  /* ------------------------------------------------------------ bridge */
  var post = null;
  function findPost() {
    if (window.orca && typeof window.orca.postMessage === 'function') {
      return function (m) { window.orca.postMessage(m); };
    }
    if (window.chrome && window.chrome.webview && typeof window.chrome.webview.postMessage === 'function') {
      return function (m) { window.chrome.webview.postMessage(JSON.stringify(m)); };
    }
    return null;
  }
  function send(msg) {
    if (!post) post = findPost();
    if (!post) { console.warn('[svg multicolor] no channel to the plugin'); return; }
    try { post(msg); } catch (e) { console.warn('[svg multicolor] postMessage', e); }
  }
  function start() {
    var tries = 0;
    (function wait() {
      var ready = window.orca && typeof window.orca.onMessage === 'function';
      if (ready || ++tries > 100) {
        if (ready) {
          window.orca.onMessage(receive);
        } else {
          window.addEventListener('message', function (ev) { receive(ev.data); });
          if (window.chrome && window.chrome.webview && window.chrome.webview.addEventListener) {
            window.chrome.webview.addEventListener('message', function (ev) { receive(ev.data); });
          }
        }
        post = findPost();
        send({ action: 'init' });
        return;
      }
      setTimeout(wait, 50);
    })();
  }

  /* ------------------------------------------------------------ status */
  function setStatus(key, params, cls, raw) {
    S.status = { key: key, params: params || null, cls: cls || '', raw: raw == null ? null : raw };
    renderStatus();
  }
  function renderStatus() {
    var st = S.status, txt = $('status_text');
    txt.textContent = st.raw != null ? st.raw : t(st.key, st.params);
    txt.className = 'status-text' + (st.cls === 'err' ? ' err' : '');
    txt.title = txt.textContent;
    $('status_dot').className = 'dot' + (S.busy ? ' busy' : st.cls === 'ok' ? ' ok' : st.cls === 'err' ? ' err' : '');
  }
  function setBar(pct) {
    var bar = $('bar');
    if (pct == null) { bar.className = 'bar'; $('bar_fill').style.width = '0'; return; }
    if (pct < 0) { bar.className = 'bar indeterminate'; $('bar_fill').style.width = ''; return; }
    bar.className = 'bar'; $('bar_fill').style.width = Math.max(2, pct) + '%';
    bar.setAttribute('aria-valuenow', String(pct));
  }

  var ACTION_BUTTONS = ['btn_run', 'btn_svg_pick', 'btn_plate_read', 'btn_remove', 'btn_queue_add', 'btn_queue_run'];
  function begin(action, key, params) {
    S.busy = action;
    ACTION_BUTTONS.forEach(function (id) { $(id).disabled = true; });
    if (key) setStatus(key, params, 'busy'); else renderStatus();
    setBar(-1);
    if (action === 'analyze') $('preview_spin').hidden = false;
  }
  function end() {
    S.busy = null;
    ACTION_BUTTONS.forEach(function (id) { $(id).disabled = false; });
    $('preview_spin').hidden = true;
    setBar(null);
    renderStatus();
    if (S.pendingAnalyze) { var q = S.pendingAnalyze; S.pendingAnalyze = null; analyze(q); }
    else if (S.pendingFaces) { S.pendingFaces = null; requestFaces(false); }
  }

  /* ------------------------------------------------------------ form */
  function readOpt(e) {
    if (e.type === 'checkbox') return e.checked;
    if (e.type === 'number' || e.type === 'range') return e.value === '' ? 0 : num(e.value, 0);
    if (e.id === 'base_filament' || e.id === 'outline_filament') return parseInt(e.value, 10) || 1;
    if (e.id === 'rotation') return num(e.value, 0);
    return e.value;
  }
  function options() {
    var o = {};
    each('[data-opt]', function (e) { o[e.getAttribute('data-opt')] = readOpt(e); });
    return o;
  }
  function fillForm(s) {
    each('[data-opt]', function (e) {
      var k = e.getAttribute('data-opt');
      if (!(k in s)) return;
      var v = s[k];
      if (e.type === 'checkbox') e.checked = !!v;
      else if (k === 'apply_width_mm' || k === 'apply_height_mm' || k === 'layer_height_mm') e.value = v ? v : '';
      else e.value = v;
    });
    S.target = s.target === 'new' ? 'new' : 'plate';
    each('input[name=target]', function (r) { r.checked = r.value === S.target; });
    updateSizeMode();
    updateLayers();
    updateMergeOut();
  }
  /* ------------------------------------------------------------ thickness in layers */
  function currentHeights() {
    var h = S.target === 'plate' ? (S.plate && S.plate.layers) : S.presetLayers;
    var lh = num($('layer_height_mm').value, 0) || (h && h.lh) || 0.2;
    return { lh: lh, h1: (h && h.h1) || lh };
  }

  // the face (or the new object) starts on the bed: its first layer is the first layer
  function onBedNow() {
    if (S.target === 'plate') {
      var f = selectedFace();
      return !!(f && f.dir === 'bottom' && !f.inner && f.z <= 0.05);
    }
    return num($('base_thickness_mm').value, 0) <= 0;
  }

  // the same plan as engine.layer_plan()
  function layerPlan() {
    var h = currentHeights(), onBed = onBedNow();
    var above = onBed && S.target === 'plate' && $('first_layer').value === 'above';
    var plan = { above: above, h1: h.h1, lh: h.lh, layers: $('thickness_mode').value === 'layers' };
    if (plan.layers) {
      plan.n = Math.max(1, Math.round(num($('thickness_layers').value, 3)));
      plan.first = onBed && !above;
      plan.mm = plan.first ? h.h1 + (plan.n - 1) * h.lh : plan.n * h.lh;
    }
    return plan;
  }

  // a decal is paint: it has no thickness, and nothing to inlay or raise
  function onDecal() {
    var f = S.target === 'plate' && selectedFace();
    return !!f && String(f.dir).indexOf('decal_') === 0;
  }

  function repeats() { return Math.max(1, Math.min(24, Math.round(num($('repeat_around').value, 1)))); }

  function updateLayers() {
    var decal = onDecal();
    $('thickness_row').hidden = decal;
    $('fit_row').hidden = decal;
    var face = S.target === 'plate' && selectedFace();
    $('repeat_row').hidden = !(face && face.full);
    updateTwins();
    $('colors').classList.toggle('no-height', decal);
    // the colors' own heights are in the unit chosen here: another unit starts over
    var unit = $('thickness_mode').value, inLayers = unit === 'layers';
    var usual = $(inLayers ? 'thickness_layers' : 'thickness_mm').value;
    if (S.heightUnit && S.heightUnit !== unit) Object.keys(S.rows).forEach(function (k) { S.rows[k].height = 0; });
    S.heightUnit = unit;
    each('#colors .c-height', function (e) {
      var c = e.closest('.crow').getAttribute('data-color');
      e.value = (S.rows[c] && S.rows[c].height) || '';
      e.placeholder = usual;
      e.step = inLayers ? '1' : '0.1';
    });
    var layers = $('thickness_mode').value === 'layers';
    $('thickness_mm_box').hidden = layers;
    $('thickness_layers').hidden = !layers;
    $('first_layer_row').hidden = !(S.target === 'plate' && onBedNow());
    var p = layerPlan(), parts = [], note = $('layers_note');
    if (p.layers) {
      if (p.first && p.n === 1) parts.push(t('layer.note_one', { mm: fmt(p.mm, 2) }));
      else if (p.first) parts.push(t('layer.note_first', { mm: fmt(p.mm, 2), h1: fmt(p.h1, 2), n: p.n - 1, lh: fmt(p.lh, 2) }));
      else parts.push(t('layer.note', { mm: fmt(p.mm, 2), n: p.n, lh: fmt(p.lh, 2) }));
    }
    if (p.above) parts.push(t('layer.starts', { mm: fmt(p.h1, 2) }));
    note.textContent = parts.join(' · ');
    note.hidden = decal || !parts.length;
  }

  // the file's own size needs no number
  function updateSizeMode() {
    var original = $('size_mode').value === 'original';
    $('size_mm').disabled = original;
    $('size_mm').parentNode.hidden = original;
  }
  function updateMergeOut() {
    var v = num($('merge_tolerance').value, 0);
    $('merge_out').textContent = v > 0 ? 'ΔE ' + v : t('opt.off');
  }
  // the page remembers what you change, in the plugin's own config
  var saveTimer = null;
  function rememberSoon() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(function () {
      var s = options();
      delete s.mirror;
      s.target = S.target;
      send({ action: 'save_settings', settings: s, quiet: true });
    }, 800);
  }

  function updateTarget() {
    $('target_plate').hidden = S.target !== 'plate';
    $('target_new').hidden = S.target !== 'new';
    $('base_opts').hidden = num($('base_thickness_mm').value, 0) <= 0;
    $('btn_run_label').textContent = t(S.target === 'plate' ? 'out.apply_plate' : 'out.add_plate');
    $('btn_run_icon').setAttribute('href', S.target === 'plate' ? '#i-apply' : '#i-add');
    $('view_place').hidden = S.target !== 'plate';
  }

  /* ------------------------------------------------------------ filaments */
  function filamentList() {
    if (S.filaments.length) return S.filaments;
    var out = [];
    for (var i = 1; i <= 16; i++) out.push({ n: i, name: '', color: '' });
    return out;
  }
  function filamentOptions(select, value) {
    select.textContent = '';
    filamentList().forEach(function (f) {
      var o = el('option', null, f.name ? f.n + ' · ' + f.name : String(f.n));
      o.value = String(f.n);
      if (String(value) === String(f.n)) o.selected = true;
      select.appendChild(o);
    });
    if (value && !select.value) {
      var extra = el('option', null, String(value)); extra.value = String(value); extra.selected = true;
      select.appendChild(extra);
    }
  }
  function filamentColor(n) {
    for (var i = 0; i < S.filaments.length; i++) if (S.filaments[i].n === n) return S.filaments[i].color || '';
    return '';
  }
  function renderBaseFilament() {
    filamentOptions($('base_filament'), S.settings.base_filament || $('base_filament').value || 1);
    filamentOptions($('outline_filament'), $('outline_filament').value || S.settings.outline_filament || 1);
  }

  /* ------------------------------------------------------------ renderers */
  function renderSvgLine() {
    var line = $('svg_line'), name = $('svg_name');
    line.className = 'file-line' + (S.svg ? ' has' : '');
    name.textContent = S.svg ? basename(S.svg) : t('src.none');
    line.title = S.svg || '';
  }

  function renderAnalysisInfo() {
    var a = S.analysis, dims = $('dims'), warn = $('warnings'), note = $('size_note');
    // the file's own size, which "Original size" keeps
    note.hidden = !(a && a.original_mm);
    if (a && a.original_mm) {
      note.textContent = t(a.physical ? 'opt.size_file' : 'opt.size_file_px',
                           { w: fmt(a.original_mm[0]), h: fmt(a.original_mm[1]) });
    }
    var view = currentView(), face = selectedFace();
    dims.className = 'dims';
    if (view === 'placement' && face) {
      var fit = placement(a, face, rotation());
      var where = faceLabel(face, S.faces.list);
      dims.textContent = fit
        ? t('prev.on_face', { design: t('prev.dims', { w: fmt(fit.w), h: fmt(fit.h) }), face: where })
        : where;
      dims.title = dims.textContent;
      if (fit && fit.past) {                    // allowed: the face's edge cuts it
        dims.textContent += ' \u00b7 ' + t('prev.past_edge');
        dims.title = dims.textContent;
      }
    }
    if (!a) {
      if (view !== 'placement' || !face) { dims.textContent = ''; dims.title = ''; }
      warn.hidden = true;
      return;
    }
    if (view !== 'placement' || !face) {
      var parts = [t('prev.dims', { w: fmt(a.size_mm[0]), h: fmt(a.size_mm[1]) })];
      parts.push(a.raw_count !== a.colors.length
        ? t('prev.colors_reduced', { n: a.colors.length, raw: a.raw_count })
        : t('prev.colors', { n: a.colors.length }));
      dims.textContent = parts.join('  ·  ');
      dims.title = dims.textContent;
    }
    warn.textContent = '';
    var lines = (a.warnings || []).concat(S.notes || []);     // notes: what the last apply said to do
    lines.forEach(function (w) { warn.appendChild(el('li', null, w)); });
    warn.hidden = !lines.length;
  }

  function currentView() {
    var v = S.view;
    var canPlace = S.target === 'plate' && !!selectedFace();
    if (v === 'auto') v = canPlace ? 'placement' : 'result';
    if (v === 'placement' && !canPlace) v = 'result';
    if (v === 'original' && !(S.analysis && S.analysis.original)) v = 'result';
    return v;
  }

  function renderPreview() {
    var a = S.analysis, res = $('preview_result'), img = $('preview_original');
    var view = currentView();
    each('#view_seg button', function (b) {
      b.setAttribute('aria-selected', String(b.getAttribute('data-view') === view));
    });
    $('preview_empty').hidden = !!a || view === 'placement';
    $('preview_place').hidden = view !== 'placement';
    $('btn_turn_view').hidden = view !== 'placement';
    if (view !== 'placement') $('paint_bar').hidden = true;
    if (view === 'placement') renderPlacement();
    renderAnalysisInfo();
    if (!a) { res.hidden = true; img.hidden = true; return; }
    if (res.getAttribute('data-src') !== a.svg + a.preview.length) {
      res.innerHTML = a.preview;   // SVG built by the plugin: numbers and hex colors only
      res.setAttribute('data-src', a.svg + a.preview.length);
    }
    if (a.original) img.src = 'data:image/svg+xml;base64,' + a.original;
    else img.removeAttribute('src');
    res.hidden = view !== 'result';
    img.hidden = view !== 'original';
    applyRecolors();
    markPicked();
  }

  function highlight(color) {
    ['preview_result', 'preview_place'].forEach(function (id) {
      var stage = $(id);
      stage.classList.toggle('focus', !!color);
      Array.prototype.forEach.call(stage.querySelectorAll('path[data-key]'), function (p) {
        p.classList.toggle('on', p.getAttribute('data-key') === color);
      });
    });
    each('.crow', function (r) { r.classList.toggle('hl', r.getAttribute('data-color') === color); });
  }

  /* ------------------------------------------------------------ surfaces */
  function rotation() { return num($('rotation').value, 0); }

  function facesMatchItem() {
    var f = S.faces, item = plateItem();
    return !!(f && S.plate && item && f.project === S.plate.project && f.object_id === item.object_id);
  }
  function facesFresh() { return facesMatchItem() && S.faces.mtime === S.plate.project_mtime; }

  function selectedFace() {
    if (!facesMatchItem()) return null;
    var list = S.faces.list;
    for (var i = 0; i < list.length; i++) if (list[i].id === S.faces.chosen) return list[i];
    return null;
  }

  function faceName(f) {
    var name = t('face.' + f.dir);
    return f.inner ? t('face.inner', { dir: name }) : name;
  }
  function faceLabel(f, list) {
    var s = t('face.label', { dir: faceName(f), w: fmt(f.w), h: fmt(f.h) });
    var twin = list.some(function (g) { return g !== f && g.dir === f.dir && !g.inner === !f.inner; });
    return twin ? s + ' · ' + t('face.at_z', { z: fmt(f.z) }) : s;
  }

  function renderFaces() {
    // the chosen face decides the first layer row; the assistant shows the
    // same list (another object's faces there would pick the wrong face)
    setTimeout(function () { updateLayers(); syncWizard(); }, 0);
    var sel = $('face_select'), f = S.faces;
    sel.textContent = '';
    if (!facesMatchItem() || !f.list.length) {
      var none = el('option', null, '—'); none.value = '';
      sel.appendChild(none);
      sel.disabled = true;
      sel.title = facesMatchItem() ? t('error.no_faces') : '';
      return;
    }
    var seen = {};
    f.list.forEach(function (x) {
      var label = faceLabel(x, f.list);
      seen[label] = (seen[label] || 0) + 1;
      if (seen[label] > 1) label += ' (' + seen[label] + ')';
      var o = el('option', null, label);
      o.value = String(x.id);
      sel.appendChild(o);
    });
    sel.disabled = false;
    sel.value = String(f.chosen);
    sel.title = sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].textContent : '';
  }

  // the same size and position the plugin will use (engine.design_size):
  // a width (automatic: 85% of the face) and a height (in proportion unless
  // given); it may cover the face and go OVERSIZE past that, cut at the
  // face's edge; smaller, it moves within the face, larger, it moves while it
  // still covers it
  function turned(w, h, rot) {
    var r = rot * Math.PI / 180, c = Math.abs(Math.cos(r)), s = Math.abs(Math.sin(r));
    return [w * c + h * s, w * s + h * c];
  }
  function placement(a, face, rot) {
    if (!a || !a.box_mm || !(a.box_mm[0] > 0 && a.box_mm[1] > 0)) return null;
    var W = a.box_mm[0], H = a.box_mm[1], one = turned(W, H, rot);
    var width = num($('apply_width_mm').value, 0), height = num($('apply_height_mm').value, 0);
    var kx = width > 0 ? width / W : num(S.settings.apply_fraction, 0.85) * Math.min(face.w / one[0], (face.band || face.h) / one[1]);
    var ky = height > 0 ? height / H : kx;
    var size = turned(W * kx, H * ky, rot), cover = Math.max(face.w / size[0], face.h / size[1]);
    if (cover * OVERSIZE < 1 - 1e-9) {
      var f0 = cover * OVERSIZE;
      kx *= f0; ky *= f0; size = [size[0] * f0, size[1] * f0]; cover = 1 / OVERSIZE;
    }
    var fit = { k: kx, kx: kx, ky: ky, kmax: kx * cover * OVERSIZE, W: W, H: H, w: size[0], h: size[1],
                roomX: face.full ? face.w / 2 : Math.abs(face.w - size[0]) / 2, roomY: Math.abs(face.h - size[1]) / 2,
                past: size[0] > face.w + 0.05 || size[1] > face.h + 0.05 };
    S.frame.ox = Math.max(-fit.roomX, Math.min(fit.roomX, S.frame.ox));
    S.frame.oy = Math.max(-fit.roomY, Math.min(fit.roomY, S.frame.oy));
    return fit;
  }

  // the design covers the whole face, in proportion and centered: no edge of
  // the face is left over (what goes past it is cut off)
  function fillFace() {
    var face = selectedFace(), a = S.analysis;
    if (!face || !a || !a.box_mm) return;
    var W = a.box_mm[0], one = turned(W, a.box_mm[1], rotation());
    var k = Math.max(face.w / one[0], face.h / one[1]);
    $('apply_width_mm').value = (Math.ceil(W * k * 10) / 10).toFixed(1);   // rounded up: no hairline left
    $('apply_height_mm').value = '';
    resetFrame();
    $('apply_width_mm').dispatchEvent(new Event('input', { bubbles: true }));
    $('apply_width_mm').dispatchEvent(new Event('change', { bubbles: true }));
  }

  var designCache = { src: null, html: '' };
  function designPaths(a) {
    var src = a.svg + ':' + a.preview.length;
    if (designCache.src !== src) {
      var paths = a.preview.match(/<path [^>]*\/>/g) || [];
      designCache = { src: src, html: paths.filter(function (p) {
        return p.indexOf('data-key="base"') < 0;           // the base plate is not applied
      }).join('') };
    }
    return designCache.html;
  }

  // translated text going into markup built as a string
  function esc(text) {
    return String(text).replace(/[&<>"]/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch];
    });
  }

  // OrcaSlicer's camera views: View menu, Ctrl+1 ... Ctrl+6 (Cmd on a Mac)
  var VIEW_KEYS = { top: 1, bottom: 2, front: 3, back: 4, left: 5, right: 6 };
  var SEEN = { top: 'place.seen_top', bottom: 'place.seen_bottom', front: 'place.seen_front',
               back: 'place.seen_back', left: 'place.seen_left', right: 'place.seen_right' };
  function viewKeys(seen) {
    var mac = /Mac|iPhone|iPad/.test(navigator.platform || '');
    return VIEW_KEYS[seen] ? (mac ? '\u2318' : 'Ctrl+') + VIEW_KEYS[seen] : '';
  }

  // the whole object around a face comes when the face is first shown (an
  // object full of holes has many faces, each seen from another side)
  function askContext(face) {
    if (face.context || face.contextAsked || !S.faces) return;
    face.contextAsked = true;
    send({ action: 'face_context', project: S.faces.project, object_id: S.faces.object_id, face_id: face.id });
  }

  // the view turned by quarter turns (only how the page shows it): the
  // sides around the face follow, and the 3x3 grid means the screen
  function viewTurn() { return ((S.viewTurn || 0) % 360 + 360) % 360; }

  function turnedSides(sides) {
    var s = sides;
    for (var k = 0; k < viewTurn() / 90; k++) s = { up: s.left, right: s.up, down: s.right, left: s.down };
    return s;
  }

  // a point of the screen (x right, y up) in the face's own frame, and back
  function screenToFace(x, y) {
    var r = viewTurn() * Math.PI / 180, c = Math.round(Math.cos(r)), s = Math.round(Math.sin(r));
    return [x * c - y * s, x * s + y * c];
  }
  function faceToScreen(x, y) {
    var r = viewTurn() * Math.PI / 180, c = Math.round(Math.cos(r)), s = Math.round(Math.sin(r));
    return [x * c + y * s, -x * s + y * c];
  }

  /* ------------------------------------------------------------ painting */
  // Brush strokes and filled areas on the chosen surface, in its own frame
  // (mm, y up): they stay on the surface when the design moves, and become
  // part of their colors, in the same layers, when applied.
  S.tool = 'move';
  S.paint = { key: null, ops: [] };
  S.brushColor = null;          // picked with the dropper; null: the color next to it
  S.lastPaint = 'brush';        // where the dropper goes back to
  var stroke = null;

  function paintKey() {
    var face = selectedFace();
    return face ? [S.faces.project, S.faces.mtime, S.faces.object_id, face.id].join('|') : null;
  }
  function paintOps() {
    var key = paintKey();
    if (S.paint.key !== key) S.paint = { key: key, ops: [] };
    return S.paint.ops;
  }
  function paintSize() { return Math.min(40, Math.max(0.4, num($('paint_size').value, 2))); }

  // the color a key is drawn with on the page (its filament's or its own)
  function colorFill(key) {
    var p = $('preview_place').querySelector('.dz path[data-key="' + key + '"]');
    return p ? getComputedStyle(p).fill : key;
  }

  function opPath(op) {
    var fill = esc(colorFill(op.color));
    if (op.kind === 'brush') {
      var d = op.points.map(function (q, i) { return (i ? 'L' : 'M') + q[0].toFixed(3) + ',' + (-q[1]).toFixed(3); }).join('');
      if (op.points.length === 1) d += 'L' + op.points[0][0].toFixed(3) + ',' + (-op.points[0][1]).toFixed(3);
      return '<path data-paint="' + esc(op.color) + '" d="' + d + '" fill="none" stroke="' + fill +
             '" stroke-width="' + op.width.toFixed(3) + '" stroke-linecap="round" stroke-linejoin="round"/>';
    }
    var rings = op.rings.map(function (r) {
      return 'M' + r.map(function (q) { return q[0].toFixed(3) + ',' + (-q[1]).toFixed(3); }).join(' ') + 'Z';
    }).join('');
    return '<path data-paint="' + esc(op.color) + '" d="' + rings + '" fill="' + fill + '" fill-rule="evenodd"/>';
  }

  function renderPaint() {
    var g = $('preview_place').querySelector('.paint');
    if (g) g.innerHTML = paintOps().map(opPath).join('');       // numbers and colors only
    renderPaintBar();
  }

  function renderPaintBar() {
    var bar = $('paint_bar'), on = currentView() === 'placement' && !!selectedFace();
    bar.hidden = !on;
    drawRulers();
    var place = $('preview_place');
    ['brush', 'bucket', 'pick'].forEach(function (k) { place.classList.toggle('tool-' + k, on && S.tool === k); });
    place.classList.toggle('picking', on && !!S.picking && (S.tool === 'brush' || S.tool === 'bucket'));
    if (!on) return;
    $('btn_rulers').setAttribute('aria-pressed', String(!!S.rulers));
    $('btn_guides').setAttribute('aria-pressed', String(!!S.guidesOn));
    var gs = guideStore();
    $('btn_guides_clear').disabled = !(gs.v.length || gs.h.length);
    each('#paint_tools button', function (b) { b.setAttribute('aria-pressed', String(b.getAttribute('data-tool') === S.tool)); });
    $('paint_size_box').hidden = S.tool !== 'brush';
    // the color the brush and the bucket use: picked, or "auto" (the one next to it)
    var sw = $('paint_color'), painting = S.tool !== 'move';
    $('paint_color_box').hidden = !painting;
    if (!painting) closePaintPop();
    sw.classList.toggle('auto', !S.brushColor);
    sw.style.background = S.brushColor ? colorFill(S.brushColor) : '';
    sw.textContent = S.brushColor ? '' : 'A';
    sw.title = t('paint.choose');
    var n = paintOps().length;
    $('paint_undo').disabled = $('paint_clear').disabled = !n;
    var hints = { pick: 'paint.hint_pick', brush: 'paint.hint_brush', bucket: 'paint.hint_bucket' };
    $('paint_hint').textContent = hints[S.tool] ? t(hints[S.tool]) : n ? t('paint.count', { n: n }) : t('paint.zoom_hint');
    var zoomed = (S.zoom || 1) > 1.001;
    $('paint_zoom_box').hidden = !zoomed;
    $('paint_zoom').textContent = t('paint.zoom', { pct: Math.round((S.zoom || 1) * 100) });
    $('paint_zoom_box').title = t('paint.zoom_hint');
  }

  /* ------------------------------------------------------------ zoom and pan (only the view) */
  var ZOOM_MAX = 12;
  var pan = null;
  function applyZoom() {
    var svg = $('preview_place').querySelector('svg'), b = S.baseVB;
    if (!svg || !b) return;
    var k = S.zoom || 1, w = b[2] / k, h = b[3] / k;
    // the view stays over the face's box
    var cx = Math.max(b[0] + w / 2, Math.min(b[0] + b[2] - w / 2, S.vc[0]));
    var cy = Math.max(b[1] + h / 2, Math.min(b[1] + b[3] - h / 2, S.vc[1]));
    S.vc = [cx, cy];
    svg.setAttribute('viewBox', [cx - w / 2, cy - h / 2, w, h].map(function (n) { return n.toFixed(3); }).join(' '));
    renderGuides();
  }
  function rootPoint(svg, e) {
    var pt = svg.createSVGPoint();
    pt.x = e.clientX; pt.y = e.clientY;
    return pt.matrixTransform(svg.getScreenCTM().inverse());
  }
  // Alt + wheel: zoom about the pointer
  function onWheel(e) {
    var svg = $('preview_place').querySelector('svg');
    if (!e.altKey || !svg || !S.baseVB || currentView() !== 'placement') return;
    e.preventDefault();
    var k0 = S.zoom || 1, k1 = Math.max(1, Math.min(ZOOM_MAX, k0 * Math.exp(-e.deltaY * 0.0015)));
    if (Math.abs(k1 - k0) < 1e-6) return;
    var p = rootPoint(svg, e);
    if (k1 <= 1.0001) {
      k1 = 1;
      S.vc = [S.baseVB[0] + S.baseVB[2] / 2, S.baseVB[1] + S.baseVB[3] / 2];
    } else {
      S.vc = [p.x - (p.x - S.vc[0]) * (k0 / k1), p.y - (p.y - S.vc[1]) * (k0 / k1)];
    }
    S.zoom = k1;
    applyZoom();
    positionDesign();
    renderPaintBar();
  }
  function fitView() {
    if (!S.baseVB) return;
    S.zoom = 1;
    S.vc = [S.baseVB[0] + S.baseVB[2] / 2, S.baseVB[1] + S.baseVB[3] / 2];
    applyZoom();
    positionDesign();
    renderPaintBar();
  }
  // the middle button, or Space + drag (as in Photoshop): move the zoomed view
  function startPan(e, svg) {
    pan = { x: e.clientX, y: e.clientY, vc: S.vc.slice(), scale: svg.getScreenCTM().a };
    $('preview_place').classList.add('panning');
    $('preview_place').setPointerCapture(e.pointerId);
  }
  function movePan(e) {
    S.vc = [pan.vc[0] - (e.clientX - pan.x) / pan.scale, pan.vc[1] - (e.clientY - pan.y) / pan.scale];
    applyZoom();
  }
  function endPan() {
    pan = null;
    S.dragEnd = Date.now();
    $('preview_place').classList.remove('panning');
  }

  // the paint's color: automatic, or one of the drawing's colors (each prints with its filament)
  function closePaintPop() {
    $('paint_pop').hidden = true;
    $('paint_color').setAttribute('aria-expanded', 'false');
  }
  function extraColors() {
    if (!S.extras || S.extras.svg !== S.svg) S.extras = { svg: S.svg, list: [] };
    return S.extras.list;
  }
  // a color that is not in the SVG: it becomes one more part, with a filament of its own
  function newExtraColor(value) {
    var key = String(value).toLowerCase();
    var known = (S.analysis ? S.analysis.colors : []).some(function (c) { return sameColor(c.color, key); });
    if (!known && !extraColors().some(function (x) { return x.color === key; })) {
      var used = {};
      Object.keys(S.rows).forEach(function (k) { used[S.rows[k].filament] = 1; });
      extraColors().forEach(function (x) { used[x.filament] = 1; });
      var pick = filamentList().filter(function (f) { return !used[f.n]; })[0] || filamentList()[0];
      extraColors().push({ color: key, filament: pick ? pick.n : 1 });
    }
    S.brushColor = key;
  }
  function togglePaintPop() {
    var pop = $('paint_pop');
    if (!pop.hidden) { closePaintPop(); return; }
    pop.textContent = '';
    function add(key, label, chip, title) {
      var b = el('button', 'fp-item' + ((S.brushColor || null) === key ? ' on' : ''));
      b.type = 'button';
      b.setAttribute('role', 'listitem');
      b.appendChild(chip);
      b.appendChild(el('span', null, label));
      b.title = title || label;
      b.addEventListener('click', function () { S.brushColor = key; closePaintPop(); renderPaintBar(); });
      pop.appendChild(b);
    }
    var auto = el('i', 'auto');
    add(null, t('paint.pop_auto'), auto, t('paint.auto'));
    function filLabel(n) {
      var fil = S.filaments.filter(function (f) { return f.n === n; })[0];
      return fil && fil.name ? fil.n + ' ' + fil.name : String(n);
    }
    ((S.analysis && S.analysis.colors) || []).forEach(function (c) {
      var st = S.rows[c.color];
      if (!st || !st.enabled) return;
      var chip = el('i');
      chip.style.background = st.recolor || c.color;
      add(c.color, st.name + ' · ' + filLabel(st.filament), chip);
    });
    // colors made here: not in the SVG, each with the filament it prints with
    extraColors().forEach(function (x) {
      var chip = el('i');
      chip.style.background = x.color;
      add(x.color, x.color + ' · ' + filLabel(x.filament), chip);
      var last = pop.lastChild, sel = el('select');
      sel.setAttribute('aria-label', t('col.filament'));
      filamentOptions(sel, x.filament);
      sel.addEventListener('click', function (e) { e.stopPropagation(); });
      sel.addEventListener('change', function () {
        x.filament = parseInt(sel.value, 10);
        last.querySelector('span').textContent = x.color + ' · ' + filLabel(x.filament);
      });
      last.appendChild(sel);
    });
    var nb = el('button', 'fp-item'), nchip = el('i', 'plus', '+');
    nb.type = 'button';
    nb.appendChild(nchip);
    nb.appendChild(el('span', null, t('paint.new_color')));
    var np = el('input'); np.type = 'color'; np.className = 'paint-new'; np.value = '#e53935';
    np.setAttribute('aria-label', t('paint.new_color'));
    np.addEventListener('change', function () { newExtraColor(np.value); closePaintPop(); renderPaintBar(); });
    nb.addEventListener('click', function () { np.click(); });
    nb.appendChild(np);
    pop.appendChild(nb);
    pop.hidden = false;
    pop.style.left = '0px';
    var over = pop.getBoundingClientRect().right - $('preview').getBoundingClientRect().right + 8;
    if (over > 0) pop.style.left = -over + 'px';       // stays inside the view
    $('paint_color').setAttribute('aria-expanded', 'true');
  }

  function setTool(tool) {
    S.tool = tool;
    if (tool === 'brush' || tool === 'bucket') S.lastPaint = tool;
    closePicker();
    renderPaintBar();
  }

  // the dropper: the color clicked (or the closest) is the one to paint with
  function pickAt(e) {
    var key = keyAt(e.clientX, e.clientY) || nearestKey(e.clientX, e.clientY);
    if (!key) return;
    S.brushColor = key;
    setTool(S.lastPaint);
  }

  function facePoint(svg, e) {
    var p = svgPoint(svg, e);
    return [p.x, -p.y];                          // the face's frame has y up
  }

  // the color under a point of the screen: the drawing's or a paint's
  function keyAt(x, y) {
    var el = document.elementFromPoint(x, y);
    var hit = el && el.closest && el.closest('#preview_place .dz path[data-key], #preview_place path[data-paint]');
    return hit ? (hit.getAttribute('data-key') || hit.getAttribute('data-paint')) : null;
  }
  // the closest color around a point (rings out to 120 px): "the color next to it"
  function nearestKey(x, y) {
    for (var r = 4; r <= 120; r += 4) {
      for (var a = 0; a < 24; a++) {
        var k = keyAt(x + r * Math.cos(a * Math.PI / 12), y + r * Math.sin(a * Math.PI / 12));
        if (k) return k;
      }
    }
    return null;
  }

  // Ctrl (or Alt, as in Photoshop) held: a click copies the color instead of painting
  function setPicking(on) {
    on = !!on;
    if (S.picking === on) return;
    S.picking = on;
    renderPaintBar();
  }

  // the brush's size, drawn where the pointer is
  function showRing(e) {
    var ring = $('preview_place').querySelector('.brush-ring'), svg = $('preview_place').querySelector('svg');
    if (!ring || !svg) return;
    if (S.tool !== 'brush' || S.picking) { ring.setAttribute('visibility', 'hidden'); return; }
    var q = facePoint(svg, e);
    ring.setAttribute('cx', q[0].toFixed(3));
    ring.setAttribute('cy', (-q[1]).toFixed(3));
    ring.setAttribute('r', (paintSize() / 2).toFixed(3));
    ring.setAttribute('visibility', 'visible');
  }

  function startStroke(e, svg) {
    // the color picked; none picked: the one where the stroke starts (or the closest)
    var key = S.brushColor || keyAt(e.clientX, e.clientY) || nearestKey(e.clientX, e.clientY);
    stroke = { svg: svg, key: key, points: [facePoint(svg, e)], moved: false, el: null };
    $('preview_place').setPointerCapture(e.pointerId);
  }
  function moveStroke(e) {
    var q = facePoint(stroke.svg, e), last = stroke.points[stroke.points.length - 1], first = stroke.points[0];
    var step = Math.max(0.15, paintSize() / 5);
    if (Math.hypot(q[0] - last[0], q[1] - last[1]) < step) return;
    stroke.points.push(q);
    if (!stroke.moved && Math.hypot(q[0] - first[0], q[1] - first[1]) >= paintSize() / 4) stroke.moved = true;
    if (!stroke.moved || !stroke.key) return;
    var g = $('preview_place').querySelector('.paint');
    if (!g) return;
    var op = { kind: 'brush', color: stroke.key, width: paintSize(), points: stroke.points };
    var tmp = document.createElementNS('http://www.w3.org/2000/svg', 'g');
    tmp.innerHTML = opPath(op);
    if (stroke.el) g.removeChild(stroke.el);
    stroke.el = tmp.firstChild;
    g.appendChild(stroke.el);
  }
  function endStroke() {
    var s = stroke;
    stroke = null;
    S.dragEnd = Date.now();
    if (!s.key) {
      setStatus('paint.no_color', null, 'warn');
    } else {
      // a drag paints a stroke, a click a dot
      paintOps().push({ kind: 'brush', color: s.key, width: paintSize(), points: s.moved ? s.points : [s.points[0]] });
    }
    renderPaint();
  }

  function bucketAt(e, svg) {
    var face = selectedFace(), item = plateItem();
    if (!face || !item || !S.svg) return;
    // a one-color design has no "color next to it": a color must be chosen (or made) first
    if (!S.brushColor && S.analysis && S.analysis.colors.length < 2) {
      setStatus('paint.no_color', null, 'warn');
      togglePaintPop();
      return;
    }
    var msg = jobMessage('paint_fill');
    msg.project = S.faces.project;
    msg.object_id = S.faces.object_id;
    msg.face_id = face.id;
    msg.point = facePoint(svg, e);
    msg.paint = paintOps();
    msg.color = S.brushColor;
    setStatus('paint.filling', null, 'busy');
    send(msg);
  }

  function onPaintFill(m) {
    var f = S.faces, face = selectedFace();
    if (!f || !face || f.project !== m.project || f.object_id !== m.object_id || f.mtime !== m.mtime ||
        String(face.id) !== String(m.face_id)) return;
    if (!m.ok) { setStatus(null, null, 'warn', m.text); return; }
    paintOps().push(m.op);
    setStatus(S.brushColor ? 'paint.filled_color' : 'paint.filled');
    renderPaint();
  }

  function onFaceContext(m) {
    var f = S.faces;
    if (!f || f.project !== m.project || f.object_id !== m.object_id || f.mtime !== m.mtime || !m.context) return;
    var face = f.list.filter(function (x) { return String(x.id) === String(m.face_id); })[0];
    if (!face) return;
    face.context = m.context;
    face.context_bounds = m.context_bounds;
    face.relief = m.relief;
    if (selectedFace() === face && currentView() === 'placement') renderPlacement();
  }

  function renderPlacement() {
    var box = $('preview_place'), face = selectedFace(), a = S.analysis;
    if (!face) { box.textContent = ''; box.removeAttribute('data-key'); return; }
    askContext(face);
    var key = [S.faces.project, S.faces.mtime, face.id, face.view, face.context ? 1 : 0, S.lang, viewTurn(),
               a ? a.svg + a.preview.length : '', face.full ? repeats() : 1].join('|');
    if (box.getAttribute('data-key') !== key) {
      box.setAttribute('data-key', key);
      // the face turned as OrcaSlicer shows it: what is left of the object's
      // turn on the plate (counterclockwise; SVG turns clockwise, Y down),
      // then by the quarter turns asked for with the turn button
      var turn = -(face.view || 0) + viewTurn(), r = turn * Math.PI / 180, c = Math.cos(r), sn = Math.sin(r);
      var xs = [], ys = [];
      [face.bounds, face.context_bounds].forEach(function (b) {
        if (!b) return;
        [[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]]].forEach(function (p) {
          xs.push(p[0] * c - p[1] * sn); ys.push(p[0] * sn + p[1] * c);
        });
      });
      var x0 = Math.min.apply(null, xs), y0 = Math.min.apply(null, ys);
      var w = Math.max.apply(null, xs) - x0, h = Math.max.apply(null, ys) - y0, size = Math.max(w, h);
      var pad = size * 0.06 + 1, fs = size * 0.035 + 0.5, room = face.sides ? pad + fs * 1.6 : pad;
      var vb = [x0 - room, y0 - room, w + 2 * room, h + 2 * room].map(function (n) { return n.toFixed(2); });
      // where the rulers start: the face's top-left corner as the view shows it
      var fb = face.bounds || [0, 0, 0, 0], fxs = [], fys = [];
      [[fb[0], fb[1]], [fb[2], fb[1]], [fb[2], fb[3]], [fb[0], fb[3]]].forEach(function (p) {
        fxs.push(p[0] * c - p[1] * sn); fys.push(p[0] * sn + p[1] * c);
      });
      S.faceOrigin = [Math.min.apply(null, fxs), Math.min.apply(null, fys)];
      S.turnDeg = turn;
      // zoom (Alt + wheel) stays while the same face is shown the same way
      S.baseVB = vb.map(Number);
      var zkey = paintKey() + '|' + viewTurn();
      if (S.zoomKey !== zkey) {
        S.zoomKey = zkey;
        S.zoom = 1;
        S.vc = [S.baseVB[0] + S.baseVB[2] / 2, S.baseVB[1] + S.baseVB[3] / 2];
      }
      // the sides of the plate around the face, as in that view of OrcaSlicer
      var sides = '';
      if (face.sides) {
        var shown = turnedSides(face.sides);
        var cx = (x0 + w / 2).toFixed(2), cy = (y0 + h / 2).toFixed(2), gap = pad * 0.5;
        var label = function (side, attrs) {
          return '<text class="side" font-size="' + fs.toFixed(2) + '" text-anchor="middle" ' + attrs + '>' +
                 esc(t('face.' + side)) + '</text>';
        };
        sides = label(shown.up, 'x="' + cx + '" y="' + (y0 - gap).toFixed(2) + '"') +
                label(shown.down, 'x="' + cx + '" y="' + (y0 + h + gap + fs).toFixed(2) + '"') +
                label(shown.left, 'transform="translate(' + (x0 - gap).toFixed(2) + ' ' + cy + ') rotate(-90)"') +
                label(shown.right, 'transform="translate(' + (x0 + w + gap).toFixed(2) + ' ' + cy + ') rotate(90)"');
      }
      var caption = [];
      if (face.seen && viewKeys(face.seen)) caption.push(t(SEEN[face.seen], { keys: viewKeys(face.seen) }));
      if (viewTurn()) caption.push(t('place.turned', { deg: viewTurn() }));
      if (face.relief) caption.push(t('place.relief'));
      // upper bound: every layer the design crosses visits each of its filaments once
      var est = S.analysis && placement(S.analysis, face, rotation());
      if (est) {
        var inks = colorsPayload().filter(function (c) { return c.enabled; }).map(function (c) { return c.filament; })
          .filter(function (f, i, all) { return all.indexOf(f) === i; }).length;
        var flat = face.dir === 'top' || face.dir === 'bottom';
        var tall = flat ? num($('thickness_mm').value, 0.6) : est.h;
        if ($('thickness_mode').value === 'layers' && flat) tall = num($('thickness_layers').value, 3) * currentHeights().lh;
        if (inks) caption.push(t('place.changes', { n: Math.ceil(tall / currentHeights().lh - 1e-6) * inks }));
      }
      var seen = caption.length ? '<div class="seen">' + esc(caption.join(' \u00b7 ')) + '</div>' : '';
      var context = face.context ? '<path class="context" d="' + face.context + '"/>' : '';
      var relief = '';
      if (face.relief) {                 // the object under a decal: shaded, stretched areas tinted
        relief = '<image href="' + face.relief + '" x="' + fb[0] + '" y="' + fb[1] + '" width="' +
                 (fb[2] - fb[0]).toFixed(2) + '" height="' + (fb[3] - fb[1]).toFixed(2) + '" preserveAspectRatio="none"/>';
      }
      var design = '';
      if (a) {
        var g = '<g class="dz">' + designPaths(a) + '</g>';
        // all around a cylinder: every copy, and each again past the seam
        var copies = g;
        if (face.full) {
          copies = '';
          for (var i = 0; i < repeats() * 3; i++) copies += '<g class="dz" data-copy="' + i + '">' + designPaths(a) + '</g>';
        }
        design = '<g class="ghost">' + g + '</g><g clip-path="url(#svgm_face)">' + copies + '</g>' +
                 '<rect class="frame"/><rect class="handle"/>';
      }
      // outlines and paths come from the plugin: numbers and hex colors only
      box.innerHTML = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="' + vb.join(' ') +
        '" preserveAspectRatio="xMidYMid meet"><defs><clipPath id="svgm_face">' +
        '<path clip-rule="evenodd" d="' + face.outline + '"/></clipPath></defs>' +
        '<g class="turn" transform="rotate(' + turn.toFixed(3) + ')">' + context +
        '<path class="face" fill-rule="evenodd" d="' + face.outline + '"/>' + relief +
        (relief ? '<g class="on-relief">' + design + '</g>' : design) +
        '<g class="paint" clip-path="url(#svgm_face)"></g><circle class="brush-ring" visibility="hidden"/>' +
        '<path class="face-edge" d="' + face.outline + '"/></g>' + sides + '</svg>' + seen;
      S.handleSize = Math.max(w, h) * 0.035;
      applyZoom();
      renderPaint();
    }
    positionDesign();
    renderPaintBar();
  }

  // where the design is on the face: its transform, its frame and handle
  function positionDesign() {
    var box = $('preview_place'), face = selectedFace(), a = S.analysis;
    var fit = face && placement(a, face, rotation());
    renderFramePos();
    if (!fit) return;
    var ox = S.frame.ox, oy = -S.frame.oy;          // this SVG has Y down
    var rest = ' ' + oy.toFixed(3) + ') rotate(' + (-rotation()) + ') scale(' + fit.kx.toFixed(6) + ' ' +
               fit.ky.toFixed(6) + ')';
    Array.prototype.forEach.call(box.querySelectorAll('.dz'), function (g) {
      var x = ox, i = g.getAttribute('data-copy');
      if (i !== null) {                                // the same places as faces.place()
        var around = face.w + 0.01, m = ox + Math.floor(i / 3) * around / repeats() + around / 2;
        x = ((m % around) + around) % around - around / 2 + [0, -around, around][i % 3];
      }
      g.setAttribute('transform', 'translate(' + x.toFixed(3) + rest);
    });
    var frame = box.querySelector('.frame'), handle = box.querySelector('.handle');
    var hs = (S.handleSize || 2) / (S.zoom || 1);      // the same size on screen at any zoom
    if (frame) {
      frame.setAttribute('x', (ox - fit.w / 2).toFixed(3)); frame.setAttribute('y', (oy - fit.h / 2).toFixed(3));
      frame.setAttribute('width', fit.w.toFixed(3)); frame.setAttribute('height', fit.h.toFixed(3));
    }
    if (handle) {
      handle.setAttribute('x', (ox + fit.w / 2 - hs / 2).toFixed(3));
      handle.setAttribute('y', (oy + fit.h / 2 - hs / 2).toFixed(3));
      handle.setAttribute('width', hs.toFixed(3)); handle.setAttribute('height', hs.toFixed(3));
    }
  }

  function renderFramePos() {
    var f = S.frame, centered = Math.abs(f.ox) < 0.05 && Math.abs(f.oy) < 0.05;
    var p = faceToScreen(f.ox, f.oy);             // as the (maybe turned) view shows it
    $('frame_pos').textContent = centered ? t('frame.centered') : t('frame.pos', { x: fmt(p[0]), y: fmt(p[1]) });
    $('btn_center').disabled = centered;
    markAlign();
  }

  // the assistant's 3×3 grid shows where the design sits now
  function markAlign() {
    var face = selectedFace(), fit = face && S.analysis && placement(S.analysis, face, rotation());
    each('#wiz_align button', function (b) {
      var on = false;
      if (fit) {
        var f = screenToFace(Number(b.getAttribute('data-ax')), Number(b.getAttribute('data-ay')));
        var ox = f[0] * fit.roomX;
        var oy = f[1] * fit.roomY;
        on = Math.abs(S.frame.ox - ox) < 0.05 && Math.abs(S.frame.oy - oy) < 0.05;
      }
      b.setAttribute('aria-pressed', String(on));
    });
  }

  function resetFrame() { S.frame.ox = 0; S.frame.oy = 0; }

  // drag the design to move it, its corner to resize it
  var drag = null;
  // a pointer position in the face's own frame (inside the turned group)
  function svgPoint(svg, e) {
    var pt = svg.createSVGPoint(), space = svg.querySelector('.turn') || svg;
    pt.x = e.clientX; pt.y = e.clientY;
    return pt.matrixTransform(space.getScreenCTM().inverse());
  }
  function startDrag(e) {
    if (e.target.closest && e.target.closest('.guide-hit')) return;      // a guide, not the design
    var face = selectedFace(), svg = $('preview_place').querySelector('svg');
    if (svg && (e.button === 1 || (e.button === 0 && S.spaceDown))) {
      e.preventDefault();                        // no autoscroll on the middle button
      startPan(e, svg);
      return;
    }
    if (S.tool !== 'move') {
      if (!face || !svg || e.button !== 0) return;
      // the dropper, or Ctrl/Alt + click with the brush or the bucket: copy the color;
      // a plain click always paints
      if (S.tool === 'pick' || e.ctrlKey || e.altKey || e.metaKey) pickAt(e);
      else if (S.tool === 'brush') startStroke(e, svg);
      else bucketAt(e, svg);
      return;
    }
    var t0 = e.target, onHandle = !!(t0.classList && t0.classList.contains('handle'));
    if (!face || !S.analysis || !svg || e.button !== 0 || e.ctrlKey || e.metaKey || (e.shiftKey && !onHandle)) return;
    if (!onHandle && !t0.closest('.dz') && !(t0.classList && t0.classList.contains('frame'))) return;
    var p = svgPoint(svg, e), fit = placement(S.analysis, face, rotation());
    drag = { svg: svg, handle: onHandle, free: onHandle && e.shiftKey, x: p.x, y: p.y, ox: S.frame.ox, oy: S.frame.oy,
             fit: fit, height: num($('apply_height_mm').value, 0) > 0, moved: false };
    $('preview_place').setPointerCapture(e.pointerId);
  }
  function moveDrag(e) {
    if (pan) { movePan(e); return; }
    if (!stroke) setPicking(e.ctrlKey || e.altKey || e.metaKey);
    showRing(e);
    if (stroke) { moveStroke(e); return; }
    if (!drag) return;
    var p = svgPoint(drag.svg, e), dx = p.x - drag.x, dy = p.y - drag.y;
    if (!drag.moved && Math.sqrt(dx * dx + dy * dy) < (S.handleSize || 2) / 4) return;
    drag.moved = true;
    if (drag.handle) {            // scale about the center (Shift: width and height on their own)
      var cx = drag.ox, cy = -drag.oy, f = drag.fit;
      var su = (p.x - cx) / (f.w / 2), sv = (p.y - cy) / (f.h / 2);
      if (drag.free) {
        var quarter = Math.round(rotation() / 90) % 2 === 1;      // the design's width along the face's height
        var kx = Math.max(1 / f.W, f.kx * (quarter ? sv : su)), ky = Math.max(1 / f.H, f.ky * (quarter ? su : sv));
        $('apply_width_mm').value = (kx * f.W).toFixed(1);
        $('apply_height_mm').value = (ky * f.H).toFixed(1);
      } else {
        var k = Math.max(1 / f.W, Math.min(f.kmax, f.kx * Math.max(su, sv)));
        $('apply_width_mm').value = (k * f.W).toFixed(1);
        if (drag.height) $('apply_height_mm').value = (f.ky * (k / f.kx) * f.H).toFixed(1);
      }
    } else {
      S.frame.ox = drag.ox + dx;
      S.frame.oy = drag.oy - dy;
      snapToGuides();
    }
    positionDesign();
    renderAnalysisInfo();
  }
  /* ------------------------------------------------------------ rulers and guides */
  // Only the view (not saved with the drawing). Rulers count mm from the face's
  // top-left corner as shown; a guide is a line in the same space, made by
  // dragging from a ruler, moved by dragging it, removed by dragging it back
  // onto the ruler (or a double click). The design snaps to the guides.
  var SNAP_PX = 6;
  function placeSvg() { return $('preview_place').querySelector('svg'); }
  function guideStore() {
    var k = S.zoomKey || '';
    S.guideSets = S.guideSets || {};
    return S.guideSets[k] || (S.guideSets[k] = { v: [], h: [] });
  }
  function readFlag(k, d) { try { var v = localStorage.getItem(k); return v === null ? d : v === '1'; } catch (e) { return d; } }
  function saveFlag(k, v) { try { localStorage.setItem(k, v ? '1' : '0'); } catch (e) { /* only the view's memory */ } }

  // a round step between labeled ticks (at least ~60 px apart) and the one between small ticks
  function niceStep(pxPerMm) {
    var want = 60 / pxPerMm, p = Math.pow(10, Math.floor(Math.log10(want))), m = want / p;
    var lead = m <= 1 ? 1 : m <= 2 ? 2 : m <= 5 ? 5 : 10;
    return [lead * p, lead * p / (lead === 2 ? 4 : 5)];
  }
  // start: mm at the ruler's first pixel; k: px per mm
  function rulerSvg(len, thick, vertical, start, k, far) {
    var st = niceStep(k), step = st[0], sub = st[1], n = Math.round(step / sub);
    var i0 = Math.floor(start / sub), i1 = Math.ceil((start + len / k) / sub), out = [];
    for (var i = i0; i <= i1; i++) {
      var mm = i * sub, px = (mm - start) * k, major = i % n === 0;
      if (px < 0 || px > len) continue;
      var len2 = major ? 10 : 4, a = far ? 0 : thick - len2, b = far ? len2 : thick, q = px.toFixed(1);   // far: the ticks hang from the view's side
      out.push(vertical ? '<line x1="' + a + '" x2="' + b + '" y1="' + q + '" y2="' + q + '"/>'
                        : '<line y1="' + a + '" y2="' + b + '" x1="' + q + '" x2="' + q + '"/>');
      if (major) {
        var label = String(parseFloat(mm.toFixed(3)));
        out.push(vertical
          ? '<text transform="translate(' + (far ? 17 : 8) + ' ' + (px + 3).toFixed(1) + ') rotate(-90)" text-anchor="end">' + label + '</text>'
          : '<text x="' + (px + 3).toFixed(1) + '" y="' + (far ? 17 : 9) + '">' + label + '</text>');
      }
    }
    return '<svg width="' + (vertical ? thick : len) + '" height="' + (vertical ? len : thick) + '">' + out.join('') + '</svg>';
  }
  function drawRulers() {
    var on = !!S.rulers && currentView() === 'placement' && !!selectedFace() && !!S.faceOrigin;
    each('#preview .ruler, #preview .ruler-corner', function (el) { el.hidden = !on; });
    $('preview').classList.toggle('rulers-on', on);
    var svg = on && placeSvg(), m = svg && svg.getScreenCTM();
    if (!m || !(m.a > 0)) return;
    var o = S.faceOrigin;
    ['ruler_t', 'ruler_b'].forEach(function (id) {
      var r = $(id).getBoundingClientRect();
      $(id).innerHTML = rulerSvg(r.width, r.height, false, (r.left - m.e) / m.a - o[0], m.a, id === 'ruler_b');
    });
    ['ruler_l', 'ruler_r'].forEach(function (id) {
      var r = $(id).getBoundingClientRect();
      $(id).innerHTML = rulerSvg(r.height, r.width, true, (r.top - m.f) / m.d - o[1], m.d, id === 'ruler_r');
    });
  }
  function drawGuides() {
    var svg = placeSvg(), b = S.baseVB;
    if (!svg || !b) return;
    var old = svg.querySelector('.guides');
    if (old) old.parentNode.removeChild(old);
    if (!S.guidesOn || !S.faceOrigin) return;
    var g = guideStore(), o = S.faceOrigin, h = '';
    var x0 = b[0] - 5000, x1 = b[0] + b[2] + 5000, y0 = b[1] - 5000, y1 = b[1] + b[3] + 5000;
    g.v.forEach(function (x, i) {
      var a = (o[0] + x).toFixed(3), l = ' x1="' + a + '" x2="' + a + '" y1="' + y0 + '" y2="' + y1 + '"';
      h += '<line class="guide"' + l + '/><line class="guide-hit" data-axis="v" data-i="' + i + '"' + l + '/>';
    });
    g.h.forEach(function (y, i) {
      var a = (o[1] + y).toFixed(3), l = ' y1="' + a + '" y2="' + a + '" x1="' + x0 + '" x2="' + x1 + '"';
      h += '<line class="guide"' + l + '/><line class="guide-hit" data-axis="h" data-i="' + i + '"' + l + '/>';
    });
    svg.insertAdjacentHTML('beforeend', '<g class="guides">' + h + '</g>');
  }
  function renderGuides() { drawGuides(); drawRulers(); }

  // drag a guide (a new one from a ruler, or an existing one)
  function trackGuide(axis, i) {
    var svg = placeSvg(), list = guideStore()[axis], o = S.faceOrigin;
    if (!svg || !o) return;
    function at(e) { var p = rootPoint(svg, e); return axis === 'v' ? p.x - o[0] : p.y - o[1]; }
    function move(e) { list[i] = at(e); drawGuides(); }
    function up(e) {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
      var near = axis === 'v' ? $('ruler_l') : $('ruler_t'), far = axis === 'v' ? $('ruler_r') : $('ruler_b');
      var a = near.getBoundingClientRect(), z = far.getBoundingClientRect();
      var onNear = !near.hidden && (axis === 'v' ? e.clientX < a.right : e.clientY < a.bottom);
      var onFar = !far.hidden && (axis === 'v' ? e.clientX > z.left : e.clientY > z.top);
      if (onNear || onFar) list.splice(i, 1);      // back onto a ruler
      renderGuides(); renderPaintBar();
    }
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  }
  function newGuide(axis, e) {
    if (!placeSvg() || !S.faceOrigin) return;
    e.preventDefault();
    var list = guideStore()[axis];
    list.push(0);
    S.guidesOn = true; saveFlag('svgm_guides', true);
    trackGuide(axis, list.length - 1);
  }
  // the design's edges and center fall on a guide when within a few pixels
  function snapToGuides() {
    var g = guideStore(), face = selectedFace(), svg = placeSvg(), m = svg && svg.getScreenCTM();
    var fit = face && placement(S.analysis, face, rotation());
    if (!S.guidesOn || !fit || !m || !(m.a > 0) || !S.faceOrigin || !(g.v.length || g.h.length)) return;
    var r = (S.turnDeg || 0) * Math.PI / 180, c = Math.cos(r), s = Math.sin(r), o = S.faceOrigin;
    var px = S.frame.ox, py = -S.frame.oy, cx = px * c - py * s, cy = px * s + py * c;     // center, as the view shows it
    var hw = (Math.abs(c) * fit.w + Math.abs(s) * fit.h) / 2, hh = (Math.abs(s) * fit.w + Math.abs(c) * fit.h) / 2;
    var thr = SNAP_PX / m.a;
    function pull(points, lines) {
      var best = 0, found = false;
      points.forEach(function (p) {
        lines.forEach(function (l) {
          var d = l - p;
          if (Math.abs(d) < thr && (!found || Math.abs(d) < Math.abs(best))) { best = d; found = true; }
        });
      });
      return best;
    }
    var dx = pull([cx - hw, cx, cx + hw], g.v.map(function (x) { return o[0] + x; }));
    var dy = pull([cy - hh, cy, cy + hh], g.h.map(function (y) { return o[1] + y; }));
    S.frame.ox += dx * c + dy * s;           // back into the face's own frame
    S.frame.oy -= -dx * s + dy * c;
  }

  // arrows move the design on the face (what the screen shows: right, up);
  // 1 mm a press, Shift: 0.1 mm. Not while typing in a field.
  var ARROWS = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, 1], ArrowDown: [0, -1] };
  function nudgeDesign(e) {
    var dir = ARROWS[e.key];
    if (!dir || e.ctrlKey || e.altKey || e.metaKey || currentView() !== 'placement' || !selectedFace()) return;
    var tag = (e.target && e.target.tagName) || '';
    if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
    e.preventDefault();
    var step = e.shiftKey ? 0.1 : 1, d = screenToFace(dir[0] * step, dir[1] * step);
    S.frame.ox += d[0];
    S.frame.oy += d[1];
    positionDesign();       // clamps to the face through placement()
    renderAnalysisInfo();
    rememberSoon();
  }
  function endDrag() {
    if (pan) { endPan(); return; }
    if (stroke) { endStroke(); return; }
    if (!drag) return;
    if (drag.moved) {
      S.dragEnd = Date.now();
      if (drag.handle) rememberSoon();
    }
    drag = null;
  }

  function requestFaces(thenApply) {
    var item = plateItem();
    if (!S.plate || !S.plate.project || !item || !item.object_id) return false;
    if (S.busy && S.busy !== 'plate') { S.pendingFaces = true; return true; }
    S.facesApply = !!thenApply;
    begin('faces', thenApply ? 'status.reading_plate' : null);
    send({ action: 'faces', project: S.plate.project, object_id: item.object_id });
    return true;
  }
  function ensureFaces() { if (!facesFresh()) requestFaces(false); }

  function onFaces(m) {
    var list = m.faces || [], want = S.faceWant, keep = null;
    if (want && want.project === m.project && want.object_id === m.object_id) {
      keep = list.filter(function (x) {
        return x.dir === want.dir && Math.abs(x.w - want.w) < 0.6 && Math.abs(x.h - want.h) < 0.6 &&
               Math.abs(x.z - want.z) < 0.6;
      })[0] || null;
    }
    S.faces = { project: m.project, object_id: m.object_id, mtime: m.mtime, list: list,
                chosen: keep ? keep.id : m.default };
    renderFaces();
    if (S.facesApply) { S.facesApply = false; sendApply(); renderPreview(); return; }
    end();
    renderPreview();
  }

  function applyMessage() {
    var item = plateItem(), face = selectedFace();
    var msg = jobMessage('apply');
    msg.project = S.plate.project;
    msg.object_id = item.object_id;
    msg.face_id = face ? face.id : null;
    msg.paint = paintOps();
    msg.replace = $('replace_prev').checked;
    if (allTwins()) {
      msg.object_ids = twins();
      var names = $('batch_names').value.split('\n').map(function (n) { return n.trim(); }).filter(Boolean);
      if (names.length) msg.pictures = names.map(function (n) { var d = textCanvas([n]); return picture(d.canvas, 1, d.widthMm); });
    }
    return msg;
  }
  function sendApply() {
    begin('apply', 'status.applying');
    send(applyMessage());
  }

  /* ------------------------------------------------------------ several designs in one apply */
  S.queue = [];
  function queueAdd() {
    var item = plateItem();
    if (S.busy || !S.svg || !S.analysis || !item || !item.object_id) { setStatus('error.no_svg', null, 'err'); return; }
    if (!facesFresh()) { ensureFaces(); setStatus('queue.wait', null, 'err'); return; }
    var q = S.queue[0];
    if (q && (q.project !== S.plate.project || q.mtime !== S.faces.mtime)) S.queue = [];   // another file: start over
    var msg = applyMessage();
    msg.mtime = S.faces.mtime;
    msg.label = t('queue.item', { svg: basename(S.svg), object: item.name });
    S.queue.push(msg);
    renderQueue();
    setStatus('queue.added', { n: S.queue.length }, 'ok');
  }
  function renderQueue() {
    var list = $('queue_list'), n = S.queue.length;
    list.textContent = '';
    S.queue.forEach(function (q) { list.appendChild(el('li', null, q.label)); });
    list.hidden = $('btn_queue_run').hidden = $('btn_queue_clear').hidden = !n;
    $('btn_queue_run').textContent = t('queue.run', { n: n });
  }
  function queueRun() {
    if (S.busy || !S.queue.length) return;
    var queue = S.queue;
    S.plateThen = function () {
      if (S.plate.project !== queue[0].project) { end(); setStatus('error.queue_stale', null, 'err'); return; }
      S.queueSent = true;
      begin('apply', 'status.applying');
      send({ action: 'apply', project: queue[0].project, queue: queue, mtime: queue[0].mtime, reopen: true,
             replace: $('replace_prev').checked, options: { apply_output: $('apply_output').value },
             filaments: S.filaments.length ? S.filaments : null });
    };
    readPlate(true);
  }

  function renderColors() {
    var box = $('colors'), a = S.analysis;
    box.textContent = '';
    $('colors_empty').hidden = !!(a && a.colors.length);
    if (!a || !a.colors.length) {
      $('colors_count').textContent = '';
      $('colors_note').hidden = true;
      $('btn_auto_fil').hidden = true;
      return;
    }
    a.colors.forEach(function (c) {
      var st = S.rows[c.color];
      var row = el('div', 'crow' + (st.enabled ? '' : ' off'));
      row.setAttribute('role', 'listitem');
      row.setAttribute('data-color', c.color);

      var use = el('input'); use.type = 'checkbox'; use.checked = st.enabled;
      use.setAttribute('aria-label', t('col.use', { name: st.name }));
      use.addEventListener('change', function () {
        st.enabled = use.checked; row.classList.toggle('off', !use.checked); renderColorsNote();
      });

      // the swatch is a color picker: the part may print as another color
      var sw = el('label', 'c-sw' + (st.recolor ? ' changed' : ''));
      sw.style.background = st.recolor || c.color;
      sw.title = st.recolor ? t('col.recolored', { from: c.color, to: st.recolor }) : t('col.recolor');
      var pick = el('input'); pick.type = 'color'; pick.value = st.recolor || c.color;
      pick.setAttribute('aria-label', t('col.recolor'));
      pick.addEventListener('input', function () {      // live, while the picker is open
        sw.style.background = pick.value;
        st.recolor = sameColor(pick.value, c.color) ? null : pick.value.toLowerCase();
        applyRecolors();
      });
      pick.addEventListener('change', function () { recolor(c, pick.value); });
      sw.appendChild(pick);

      var name = el('input'); name.type = 'text'; name.value = st.name; name.spellcheck = false;
      name.setAttribute('aria-label', t('col.name'));
      name.addEventListener('input', function () { st.name = name.value; st.nameEdited = true; });

      var fil = el('div', 'c-fil');
      var fsw = el('i', 'fsw');
      var sel = el('select'); sel.setAttribute('aria-label', t('col.filament'));
      filamentOptions(sel, st.filament);
      var paint = function () {
        var col = filamentColor(parseInt(sel.value, 10));
        fsw.className = 'fsw' + (col ? '' : ' none');
        fsw.style.background = col || '';
        fsw.title = col ? t('col.filament_color', { color: col }) : '';
        var opt = sel.options[sel.selectedIndex];
        sel.title = opt ? opt.textContent : '';     // the whole name, when the select cuts it
      };
      sel.addEventListener('change', function () {
        st.filament = parseInt(sel.value, 10); st.filEdited = true; paint(); renderColorsNote();
      });
      paint();
      fil.appendChild(fsw); fil.appendChild(sel);

      var pct = el('span', 'c-pct', fmt(c.area_pct, c.area_pct < 1 ? 2 : 1) + '%');
      pct.title = t('col.area', { mm2: fmt(c.area_mm2) });
      var meta = el('div', 'c-meta');
      meta.appendChild(el('span', null, t('col.shapes', { n: c.shapes })));
      if (c.merged && c.merged.length) {
        var m = el('span', 'tag', t('col.merged', { n: c.merged.length })); m.title = c.merged.join('  ');
        meta.appendChild(m);
      }
      if (c.background) {
        var b = el('span', 'tag bg', t('col.background')); b.title = t('col.background_hint');
        meta.appendChild(b);
      }
      if (st.recolor) {
        var back = el('button', 'tag reset', '↺'); back.type = 'button';
        back.title = t('col.reset_color', { color: c.color });
        back.setAttribute('aria-label', back.title);
        back.addEventListener('click', function () { recolor(c, null); });
        meta.insertBefore(back, meta.firstChild);
      }
      // the filament gets its own line, for its name; the details go below
      var line2 = el('div', 'c-line2');
      line2.appendChild(fil);
      // a height of its own, in the unit of "Color thickness": stepped relief
      var high = el('input', 'c-height'); high.type = 'number'; high.min = '0';
      high.step = $('thickness_mode').value === 'layers' ? '1' : '0.1';
      high.value = st.height || '';
      high.placeholder = $($('thickness_mode').value === 'layers' ? 'thickness_layers' : 'thickness_mm').value;
      high.title = t('col.height');
      high.setAttribute('aria-label', t('col.height'));
      high.addEventListener('input', function () { st.height = Math.max(0, num(high.value, 0)); });
      line2.appendChild(high);

      row.appendChild(use); row.appendChild(sw); row.appendChild(name); row.appendChild(pct);
      row.appendChild(line2); row.appendChild(meta);
      row.addEventListener('mouseenter', function () { highlight(c.color); });
      row.addEventListener('mouseleave', function () { highlight(null); });
      row.addEventListener('focusin', function () { highlight(c.color); });
      row.addEventListener('focusout', function () { highlight(null); });
      box.appendChild(row);
    });
    $('btn_auto_fil').hidden = !S.filaments.some(function (f) { return !!f.color; });
    updateLayers();                      // the rows' own heights: unit and placeholder
    renderColorsNote();
  }

  function renderColorsNote() {
    var a = S.analysis, note = $('colors_note');
    if (!a) { note.hidden = true; return; }
    var on = a.colors.filter(function (c) { return S.rows[c.color].enabled; });
    $('colors_count').textContent = on.length + '/' + a.colors.length;
    var used = {};
    on.forEach(function (c) { used[S.rows[c.color].filament] = 1; });
    var nFil = S.filaments.length;
    var beyond = nFil && Object.keys(used).some(function (n) { return parseInt(n, 10) > nFil; });
    var shared = Object.keys(used).length < on.length;
    note.textContent = beyond ? t('col.beyond_filaments', { n: nFil }) : shared ? t('col.shared') : '';
    note.hidden = !(beyond || shared);
  }

  function mergeRows(colors) {
    var rows = {};
    colors.forEach(function (c) {
      var old = S.rows[c.color];
      var recolor = old ? old.recolor : null;
      var suggested = recolor ? old.suggested : c.filament;
      rows[c.color] = {
        name: old && (old.nameEdited || recolor) ? old.name : c.name,
        nameEdited: !!(old && old.nameEdited),
        filament: old && old.filEdited ? old.filament : suggested,
        filEdited: !!(old && old.filEdited),
        enabled: old ? old.enabled : true,
        height: old ? old.height : 0,
        suggested: suggested,
        recolor: recolor
      };
    });
    S.rows = rows;
  }

  /* ------------------------------------------------------------ recolor */
  function sameColor(a, b) { return String(a || '').toLowerCase() === String(b || '').toLowerCase(); }

  function colorIndex(color) {
    var list = S.analysis ? S.analysis.colors : [];
    for (var i = 0; i < list.length; i++) if (list[i].color === color) return i + 1;
    return 0;
  }

  function analysisColor(key) {
    var list = S.analysis ? S.analysis.colors : [];
    for (var i = 0; i < list.length; i++) if (list[i].color === key) return list[i];
    return null;
  }

  // a part printed as another color: name and filament follow the new color
  // unless the user chose them. Returns the color to describe, if any.
  function setRecolor(key, value) {
    var st = S.rows[key], c = analysisColor(key);
    if (!st || !c) return null;
    st.recolor = value && !sameColor(value, key) ? value.toLowerCase() : null;
    st.describing = !!st.recolor;
    if (!st.recolor) {
      if (!st.nameEdited) st.name = c.name;
      st.suggested = c.filament;
      if (!st.filEdited) st.filament = c.filament;
    }
    return st.recolor;
  }

  function describeColors(list) {
    var wanted = list.filter(function (c, i) { return c && list.indexOf(c) === i; });
    if (wanted.length) {
      send({ action: 'describe_colors', colors: wanted, filaments: S.filaments.length ? S.filaments : null });
    }
  }

  function recolor(c, value) {
    describeColors([setRecolor(c.color, value)]);
    renderColors();
    applyRecolors();
  }

  /* ------------------------------------------------------------ pick colors in the drawing */
  // a click on a color of the drawing opens its filaments; Ctrl (or Shift)
  // + click adds colors, and the choice goes to every selected one
  var picked = [];

  function markPicked() {
    ['preview_result', 'preview_place'].forEach(function (id) {
      var stage = $(id);
      stage.classList.toggle('picking', picked.length > 0);
      Array.prototype.forEach.call(stage.querySelectorAll('path[data-key]'), function (p) {
        p.classList.toggle('sel', picked.indexOf(p.getAttribute('data-key')) >= 0);
      });
    });
    each('.crow', function (r) { r.classList.toggle('sel', picked.indexOf(r.getAttribute('data-color')) >= 0); });
  }

  function openPicker(key, add, x, y) {
    if (!S.rows[key]) return;
    if (add) {
      var at = picked.indexOf(key);
      if (at >= 0) picked.splice(at, 1); else picked.push(key);
      if (!picked.length) { closePicker(); return; }
    } else {
      picked = [key];
    }
    markPicked();
    renderPicker();
    placePicker(x, y);
  }

  function renderPicker() {
    var rows = picked.map(function (k) { return S.rows[k]; });
    var shown = picked.map(function (k) { return S.rows[k].recolor || k; });
    var one = rows.length === 1;
    $('fp_sw').style.background = one ? shown[0] : 'linear-gradient(90deg, ' + shown.map(function (c, i) {
      return c + ' ' + (100 * i / shown.length) + '% ' + (100 * (i + 1) / shown.length) + '%';
    }).join(', ') + ')';
    $('fp_name').textContent = one ? rows[0].name : t('pop.many', { n: rows.length });
    var common = rows.every(function (r) { return r.filament === rows[0].filament; }) ? rows[0].filament : null;
    var list = $('fp_list');
    list.textContent = '';
    filamentList().forEach(function (f) {
      var b = el('button', 'fp-item' + (f.n === common ? ' on' : ''));
      b.type = 'button';
      b.setAttribute('role', 'listitem');
      var chip = el('i');
      if (f.color) chip.style.background = f.color; else chip.className = 'fsw none';
      b.appendChild(chip);
      b.appendChild(el('span', null, f.name ? f.n + ' · ' + f.name : String(f.n)));
      b.title = b.textContent;
      b.addEventListener('click', function () { applyFilament(f); });
      list.appendChild(b);
    });
    $('fp_color').value = shown[0];
    $('fp_off').textContent = t(rows.every(function (r) { return !r.enabled; }) ? 'pop.on' : 'pop.off');
    $('fil_pop').hidden = false;
  }

  function placePicker(x, y) {
    var pop = $('fil_pop'), box = $('preview').getBoundingClientRect();
    var left = Math.min(x - box.left + 12, box.width - pop.offsetWidth - 8);
    var top = Math.min(y - box.top + 12, box.height - pop.offsetHeight - 8);
    pop.style.left = Math.max(8, left) + 'px';
    pop.style.top = Math.max(8, top) + 'px';
  }

  function closePicker() {
    $('fil_pop').hidden = true;
    picked = [];
    markPicked();
  }

  function finishPick(toDescribe) {
    describeColors(toDescribe || []);
    closePicker();
    renderColors();
    applyRecolors();
  }

  // the chosen filament, and its color in the drawing, as it will print
  function applyFilament(f) {
    var names = picked.map(function (key) {
      var st = S.rows[key];
      st.enabled = true;
      var c = f.color ? setRecolor(key, f.color) : null;
      st.filament = f.n;
      st.filEdited = true;
      return c;
    });
    finishPick(names);
  }

  function onColorsInfo(m) {
    var items = m.items || {};
    Object.keys(S.rows).forEach(function (key) {
      var st = S.rows[key], info = st.recolor && items[st.recolor];
      if (!st.describing || !info) return;
      st.describing = false;
      if (!st.nameEdited && info.name) st.name = colorIndex(key) + '-' + info.name;
      if (info.filament) {
        st.suggested = info.filament;
        if (!st.filEdited) st.filament = info.filament;
      }
    });
    renderColors();
  }

  // the previews keep the SVG's colors in data-key; the fill shows the part's
  function applyRecolors() {
    ['preview_result', 'preview_place'].forEach(function (id) {
      Array.prototype.forEach.call($(id).querySelectorAll('path[data-key]'), function (p) {
        var st = S.rows[p.getAttribute('data-key')];
        if (st) p.setAttribute('fill', st.recolor || p.getAttribute('data-key'));
      });
    });
  }

  function renderPlate() {
    var m = S.plate, sel = $('plate_object'), state = $('plate_state');
    var prev = sel.value;
    sel.textContent = '';
    if (!m) { state.textContent = ''; state.className = 'note'; return; }
    var objs = m.objects || [];
    objs.forEach(function (o, i) {
      var size = o.size ? o.size.map(function (v) { return fmt(v); }).join(' × ') + ' mm' : '';
      var label = o.name + (size ? ' · ' + size : '');
      if (m.project && !o.object_id) label += '  (' + t('plate.not_saved') + ')';
      var opt = el('option', null, label);
      opt.value = String(i);
      opt.disabled = !o.object_id;
      sel.appendChild(opt);
    });
    if (!objs.length) {
      var none = el('option', null, t('status.plate_empty')); none.value = ''; none.disabled = true;
      sel.appendChild(none);
    }
    if (prev && sel.querySelector('option[value="' + prev + '"]:not([disabled])')) sel.value = prev;
    else {
      var first = sel.querySelector('option:not([disabled])');
      if (first) sel.value = first.value;
    }
    var text, cls;
    if (!objs.length) { text = t('status.plate_empty'); cls = 'err'; }
    else if (!m.project) { text = t('status.plate_unsaved'); cls = 'err'; }
    else if (m.project_error) { text = m.project_error; cls = 'err'; }
    else if (m.dirty && !onlyPresetsUnsaved(m)) { text = t('apply.dirty'); cls = 'warn'; }
    else if (m.dirty) { text = t('plate.presets_only', { name: basename(m.project) }); cls = 'ok'; }
    else { text = t('plate.project', { name: basename(m.project) }); cls = 'ok'; }
    state.textContent = text;
    state.className = 'note ' + cls;
    state.title = m.project || '';
  }

  /* ------------------------------------------------------------ actions */
  function analyze(opt) {
    opt = opt || {};
    if (!S.svg) { if (!opt.quiet) setStatus('error.no_svg', null, 'err'); return; }
    if (S.busy) { S.pendingAnalyze = opt; return; }
    S.quiet = !!opt.quiet;
    begin('analyze', opt.quiet ? null : 'status.analyzing', { name: basename(S.svg) });
    var opts = options();
    opts.hidden_layers = S.hiddenLayers;
    send({ action: 'analyze', svg: S.svg, options: opts, levels: !!(S.askColors || S.wiz.open),
           filaments: S.filaments.length ? S.filaments : null });
  }
  var reTimer = null;
  function scheduleAnalyze() {
    if (!S.svg) return;
    clearTimeout(reTimer);
    reTimer = setTimeout(function () { reTimer = null; analyze({ quiet: true }); }, 650);
  }

  function colorsPayload() {
    if (!S.analysis) return [];
    var out = S.analysis.colors.map(function (c) {
      var st = S.rows[c.color];
      return { color: c.color, name: st.name, filament: st.filament, enabled: st.enabled,
               recolor: st.recolor || null, height: st.height || 0 };
    });
    extraColors().forEach(function (x) {
      out.push({ color: x.color, name: '', filament: x.filament, enabled: true, recolor: null });
    });
    return out;
  }

  function jobMessage(action) {
    var opts = options();
    opts.hidden_layers = S.hiddenLayers;
    if (S.target === 'plate') { opts.offset_x_mm = S.frame.ox; opts.offset_y_mm = S.frame.oy; }
    return { action: action, svg: S.svg, options: opts, colors: colorsPayload(), reopen: true,
             filaments: S.filaments.length ? S.filaments : null };
  }

  function run() {
    if (S.busy) return;
    if (!S.svg) { setStatus('error.no_svg', null, 'err'); return; }
    if (reTimer || !S.analysis || S.analysis.svg_input !== S.svg) {
      clearTimeout(reTimer); reTimer = null;
      analyze();                   // the colors must be on screen before anything is built
      return;
    }
    $('btn_open_folder').hidden = true;
    if (S.target === 'plate') { readPlate(true); return; }
    begin('generate', 'status.generating');
    send(jobMessage('generate'));
  }

  function readPlate(thenApply) {
    if (S.busy) return;
    S.plateApply = !!thenApply;
    S.plateReadAt = Date.now();
    begin('plate', thenApply ? 'status.reading_plate' : null);
    send({ action: 'plate' });
  }

  function plateItem() {
    var sel = $('plate_object');
    if (!S.plate || !sel.value) return null;
    return (S.plate.objects || [])[parseInt(sel.value, 10)] || null;
  }

  function pick() {
    if (S.busy) return;
    $('pick_fallback').hidden = true;
    begin('pick', 'status.picking');
    var dir = S.svg ? S.svg.replace(/[\\/][^\\/]*$/, '') : '';
    send({ action: 'pick', kind: 'svg', initial: dir });
  }

  function upload(input) {
    var f = input.files && input.files[0];
    input.value = '';
    svgFile(f);
  }
  function svgFile(f) {
    if (!f) return;
    if (f.size > LIMIT) { setStatus('error.too_big', null, 'err'); return; }
    var r = new FileReader();
    r.onload = function () {
      begin('upload', 'status.uploading', { name: f.name });
      send({ action: 'upload', kind: 'svg', name: f.name, data: r.result, binary: false });
    };
    r.onerror = function () { setStatus('error.read_file', null, 'err'); };
    r.readAsText(f);
  }

  /* ------------------------------------------------------------ images and text */
  var TRACE_SIDE = 600, TEXT_PX = 200, TEXT_SIDE = 1600;

  // the canvas's pixels go to the plugin, which saves them as an SVG
  function picture(canvas, colors, widthMm) {
    var data = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data;
    var parts = [];
    for (var i = 0; i < data.length; i += 0x8000) parts.push(String.fromCharCode.apply(null, data.subarray(i, i + 0x8000)));
    return { width: canvas.width, height: canvas.height, data: btoa(parts.join('')), colors: colors, width_mm: widthMm };
  }
  function sendPicture(canvas, name, colors, widthMm) {
    var msg = picture(canvas, colors, widthMm);
    msg.action = 'trace'; msg.name = name;
    begin('trace', 'status.uploading', { name: name });
    send(msg);
  }

  function uploadImage(input) {
    var f = input.files && input.files[0];
    input.value = '';
    imageFile(f);
  }
  function imageFile(f) {
    if (!f || S.busy) return;
    if (f.size > LIMIT) { setStatus('error.too_big', null, 'err'); return; }
    var url = URL.createObjectURL(f), img = new Image();
    img.onload = function () {
      var k = Math.min(1, TRACE_SIDE / Math.max(img.naturalWidth, img.naturalHeight));
      var c = document.createElement('canvas');
      c.width = Math.max(1, Math.round(img.naturalWidth * k));
      c.height = Math.max(1, Math.round(img.naturalHeight * k));
      c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(url);
      sendPicture(c, f.name.replace(/\.[^.]*$/, ''), num($('max_colors').value, 0) || 8, 100);
    };
    img.onerror = function () { URL.revokeObjectURL(url); setStatus('error.picture', null, 'err'); };
    img.src = url;
  }

  /* ------------------------------------------------------------ dropped or pasted */
  // an SVG or a picture dropped on the page, or pasted (also SVG code copied as text)
  function takeFile(f) {
    if (!f || S.busy) return false;
    if (/\.svg$/i.test(f.name || '') || f.type === 'image/svg+xml') { svgFile(f); return true; }
    if (/^image\//.test(f.type || '')) { imageFile(f); return true; }
    return false;
  }
  function hasFiles(e) {
    return !!(e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') >= 0);
  }
  function wireDrop() {
    window.addEventListener('dragover', function (e) { if (hasFiles(e)) e.preventDefault(); });
    window.addEventListener('drop', function (e) {
      if (!hasFiles(e)) return;
      e.preventDefault();                       // or the window opens the file in place of the page
      if (!takeFile(e.dataTransfer.files[0])) setStatus('drop.unknown', null, 'err');
    });
    document.addEventListener('paste', function (e) {
      var tag = (e.target && e.target.tagName) || '', cd = e.clipboardData;
      if (!cd || tag === 'INPUT' || tag === 'TEXTAREA' || S.busy) return;
      for (var i = 0; i < (cd.items || []).length; i++) {
        if (cd.items[i].kind === 'file' && takeFile(cd.items[i].getAsFile())) { e.preventDefault(); return; }
      }
      var text = cd.getData('text/plain') || '';
      if (!/<svg[\s>]/i.test(text)) return;
      e.preventDefault();
      if (text.length > LIMIT) { setStatus('error.too_big', null, 'err'); return; }
      begin('upload', 'status.uploading', { name: "pasted.svg" });
      send({ action: 'upload', kind: 'svg', name: "pasted.svg", data: text, binary: false });
    });
  }

  // the lettering drawn with the form's font, color and arc
  function textCanvas(lines) {
    var family = '"' + ($('text_font').value.replace(/["\\]/g, '') || 'Arial') + '", sans-serif';
    var weight = $('text_bold').checked ? 'bold ' : '';
    var arc = lines.length === 1 ? Math.max(-300, Math.min(300, num($('text_arc').value, 0))) * Math.PI / 180 : 0;
    var c = document.createElement('canvas'), g = c.getContext('2d'), px = TEXT_PX, spots, box;
    var layout = function () {
      g.font = weight + px + 'px ' + family;
      if (!arc) {
        var w = Math.max.apply(null, lines.map(function (l) { return g.measureText(l).width; }));
        box = [-(w + px) / 2, 0, (w + px) / 2, (lines.length * 1.25 + 0.5) * px];
        spots = lines.map(function (l, i) { return [l, 0, px * (1.15 + i * 1.25), 0]; });
        return;
      }
      var chars = Array.from(lines[0]), total = g.measureText(lines[0]).width;
      var r = Math.max(px, total / Math.abs(arc)), up = arc > 0 ? 1 : -1, done = '';
      box = [1e9, 1e9, -1e9, -1e9];
      spots = chars.map(function (ch) {
        var before = g.measureText(done).width;
        done += ch;
        var a = ((before + g.measureText(done).width) / 2 - total / 2) / r;
        var x = r * Math.sin(a), y = -up * r * Math.cos(a);
        box = [Math.min(box[0], x - px * 1.3), Math.min(box[1], y - px * 1.3),
               Math.max(box[2], x + px * 1.3), Math.max(box[3], y + px * 1.3)];
        return [ch, x, y, up * a];
      });
    };
    layout();
    var k = Math.min(1, TEXT_SIDE / (box[2] - box[0]), TEXT_SIDE / (box[3] - box[1]));
    if (k < 1) { px *= k; layout(); }
    c.width = Math.ceil(box[2] - box[0]); c.height = Math.ceil(box[3] - box[1]);
    g.font = weight + px + 'px ' + family;             // resizing the canvas forgot it
    g.fillStyle = $('text_color').value;
    g.textAlign = 'center'; g.textBaseline = 'alphabetic';
    spots.forEach(function (p) {
      g.save(); g.translate(p[1] - box[0], p[2] - box[1]); g.rotate(p[3]); g.fillText(p[0], 0, 0); g.restore();
    });
    // "letter height" is a capital's
    var cap = g.measureText('H').actualBoundingBoxAscent || px * 0.72;
    return { canvas: c, widthMm: c.width * num($('text_mm').value, 12) / cap };
  }

  function makeText() {
    var lines = $('text_value').value.replace(/\s+$/, '').split('\n');
    if (S.busy || !lines.join('').trim()) return;
    var drawn = textCanvas(lines);
    var name = lines.join(' ').replace(/[^\w\u00C0-\u024F -]/g, '').trim().slice(0, 40) || 'text';
    sendPicture(drawn.canvas, name, 1, drawn.widthMm);
  }

  /* ------------------------------------------------------------ the same on identical objects */
  function twins() {
    var item = S.target === 'plate' && plateItem();
    if (!item) return [];
    var like = function (o) { return JSON.stringify([o.size, o.parts]); };
    return (S.plate.objects || []).filter(function (o) { return o.object_id && like(o) === like(item); })
      .map(function (o) { return o.object_id; })
      .filter(function (id, i, all) { return all.indexOf(id) === i; });
  }
  function allTwins() { return !$('all_row').hidden && $('apply_all').checked; }

  /* ------------------------------------------------------------ remove, backups */
  function removeDesign() {
    var item = plateItem();
    if (S.busy || !item) return;
    S.plateThen = function () {
      begin('remove', 'status.removing');
      send({ action: 'remove', project: S.plate.project, object_id: item.object_id,
             object_ids: allTwins() ? twins() : null, options: options() });
    };
    readPlate(true);
  }
  function onBackups(m) {
    var sel = $('backup_list');
    if (!S.plate || m.project !== S.plate.project) return;
    sel.textContent = '';
    (m.items || []).forEach(function (b) { sel.add(new Option(b.time, b.name)); });
    if (!sel.length) { var none = new Option(t('plate.no_backups'), ''); none.disabled = true; sel.add(none); }
    $('btn_restore').disabled = !(m.items || []).length;
  }
  function restoreBackup() {
    var name = $('backup_list').value;
    if (S.busy || !name || !S.plate || !S.plate.project) return;
    begin('restore', 'status.restoring');
    send({ action: 'restore', project: S.plate.project, name: name });
  }

  function updateTwins() {
    var n = twins().length;
    $('all_row').hidden = n < 2;
    $('all_count').textContent = n < 2 ? '' : '(' + n + ')';
    $('names_box').hidden = n < 2 || !$('apply_all').checked;
  }

  /* ------------------------------------------------------------ saved arts */
  var ARTS = {}, artPending = null;
  function saveArt() {
    var name = $('art_name').value.trim();
    if (!name || !S.svg || !S.analysis) { setStatus('error.no_svg', null, 'err'); return; }
    var msg = jobMessage('save');
    send({ action: 'arts', save: name, art: { svg: S.svg, options: msg.options, rows: S.rows,
                                              frame: { ox: S.frame.ox, oy: S.frame.oy } } });
  }
  function onArts(m) {
    ARTS = m.arts || {};
    var list = $('art_list');
    list.length = 1;
    Object.keys(ARTS).sort().forEach(function (n) { list.add(new Option(n, n)); });
    if (m.saved) { list.value = m.saved; setStatus('art.saved', { name: m.saved }, 'ok'); }
  }
  function loadArt() {
    var art = ARTS[$('art_list').value];
    if (!art || S.busy) return;
    $('art_name').value = $('art_list').value;
    var opts = art.options || {};
    opts.target = S.target;
    fillForm(opts);
    useSvg(art.svg);
    artPending = art;                       // colors and position once the drawing is read
    S.askColors = false;
  }
  function applyArt() {
    var art = artPending;
    if (!art || art.svg !== S.svg) return;
    artPending = null;
    Object.keys(art.rows || {}).forEach(function (k) { if (S.rows[k]) S.rows[k] = art.rows[k]; });
    S.hiddenLayers = (art.options || {}).hidden_layers || [];
    S.frame.ox = (art.frame || {}).ox || 0;
    S.frame.oy = (art.frame || {}).oy || 0;
  }

  /* ------------------------------------------------------------ 3D preview */
  var V3 = { yaw: -0.5, pitch: 0.45, zoom: 1 };

  function ask3d() {
    if (S.busy) return;
    if (!S.svg || !S.analysis) { setStatus('error.no_svg', null, 'err'); return; }
    var msg = jobMessage('preview3d');
    msg.target = S.target;
    if (S.target === 'plate') {
      var item = plateItem(), face = selectedFace();
      if (!item || !face) { setStatus('error.no_faces', null, 'err'); return; }
      msg.project = S.plate.project; msg.object_id = item.object_id; msg.face_id = face.id; msg.paint = paintOps();
    }
    begin('preview3d', 'status.analyzing', { name: '' });
    send(msg);
  }

  // the corners arrive deflated, on a 16-bit grid (see pack_preview)
  function unpack3d(m) {
    return Promise.all(m.groups.map(function (g) {
      var bin = atob(g.data), bytes = new Uint8Array(bin.length);
      for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      var plain = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate'));
      return new Response(plain).arrayBuffer().then(function (buf) {
        var q = new Int16Array(buf), p = new Float32Array(q.length);
        for (var i = 0; i < q.length; i++) p[i] = m.low[i % 3] + q[i] * m.step;
        return { color: g.color, over: g.over, points: p };
      });
    }));
  }

  function on3d(m) {
    if (S.busy === 'preview3d') end();
    Promise.resolve().then(function () { return unpack3d(m); }).then(show3d).catch(function (e) {
      $('viewer').hidden = true;
      setStatus('error.unexpected', { detail: String(e && e.message || e) }, 'err');
    });
  }

  function show3d(groups) {
    $('viewer').hidden = false;
    var cv = $('viewer_canvas'), gl = V3.gl || (V3.gl = cv.getContext('webgl'));
    if (!gl) { $('viewer').hidden = true; setStatus('error.no_webgl', null, 'err'); return; }
    if (!V3.prog) {
      var prog = gl.createProgram();
      [[gl.VERTEX_SHADER, 'attribute vec3 p,n; uniform mat3 r; uniform vec3 c,s; varying float l;' +
        'void main(){vec3 q=r*(p-c); l=.35+.65*abs(normalize(r*n).z*.8+normalize(r*n).y*.2); gl_Position=vec4(q.x*s.x,q.y*s.y,-q.z*s.z,1.);}'],
       [gl.FRAGMENT_SHADER, 'precision mediump float; uniform vec3 k; varying float l; void main(){gl_FragColor=vec4(k*l,1.);}']
      ].forEach(function (d) { var sh = gl.createShader(d[0]); gl.shaderSource(sh, d[1]); gl.compileShader(sh); gl.attachShader(prog, sh); });
      gl.linkProgram(prog); V3.prog = prog;
    }
    var lo = [1e9, 1e9, 1e9], hi = [-1e9, -1e9, -1e9];
    (V3.groups || []).forEach(function (g) { gl.deleteBuffer(g.buf); });
    V3.groups = groups.map(function (g) {
      var p = g.points, out = new Float32Array(p.length * 2);
      for (var t = 0; t < p.length; t += 9) {
        var ax = p[t + 3] - p[t], ay = p[t + 4] - p[t + 1], az = p[t + 5] - p[t + 2];
        var bx = p[t + 6] - p[t], by = p[t + 7] - p[t + 1], bz = p[t + 8] - p[t + 2];
        var nx = ay * bz - az * by, ny = az * bx - ax * bz, nz = ax * by - ay * bx;
        for (var v = 0; v < 3; v++) {
          var o = (t + v * 3) * 2;
          for (var d = 0; d < 3; d++) {
            var x = p[t + v * 3 + d];
            out[o + d] = x; lo[d] = Math.min(lo[d], x); hi[d] = Math.max(hi[d], x);
          }
          out[o + 3] = nx; out[o + 4] = ny; out[o + 5] = nz;
        }
      }
      var buf = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, buf); gl.bufferData(gl.ARRAY_BUFFER, out, gl.STATIC_DRAW);
      var hex = /^#[0-9a-f]{6}$/i.test(g.color) ? g.color : '#9aa0a6';
      return { buf: buf, count: p.length / 3, over: g.over,
               rgb: [1, 3, 5].map(function (i) { return parseInt(hex.substr(i, 2), 16) / 255; }) };
    });
    V3.center = [0, 1, 2].map(function (d) { return (lo[d] + hi[d]) / 2; });
    var sum = [0, 0, 0], count = 0;
    groups.forEach(function (g) {
      if (g.color === '#9aa0a6') return;
      for (var i = 0; i < g.points.length; i++) sum[i % 3] += g.points[i];
      count += g.points.length / 3;
    });
    var to = sum.map(function (v, d) { return count ? v / count - V3.center[d] : 0; });
    var flatLen = Math.hypot(to[0], to[1]), len = Math.hypot(flatLen, to[2]);
    V3.zoom = 1;
    V3.yaw = flatLen > 0.2 * len ? Math.atan2(to[0], -to[1]) - 0.25 : -0.5;
    V3.pitch = len > 1e-6 ? Math.max(0.25, Math.min(1.35, Math.asin(to[2] / len))) : 0.45;
    V3.radius = Math.sqrt([0, 1, 2].reduce(function (s, d) { return s + Math.pow(hi[d] - lo[d], 2); }, 0)) / 2 || 1;
    draw3d();
  }

  function draw3d() {
    var gl = V3.gl, cv = $('viewer_canvas');
    if (!gl || $('viewer').hidden) return;
    var ratio = window.devicePixelRatio || 1;
    cv.width = cv.clientWidth * ratio; cv.height = cv.clientHeight * ratio;
    gl.viewport(0, 0, cv.width, cv.height);
    gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.DEPTH_TEST); gl.depthFunc(gl.LEQUAL); gl.useProgram(V3.prog);
    var cy = Math.cos(V3.yaw), sy = Math.sin(V3.yaw), cp = Math.cos(V3.pitch), sp = Math.sin(V3.pitch);
    // turned about the plate's Z, then tipped: screen x, screen y, toward the eye (columns)
    gl.uniformMatrix3fv(gl.getUniformLocation(V3.prog, 'r'), false,
      [cy, -sy * sp, sy * cp, sy, cy * sp, -cy * cp, 0, cp, sp]);
    var k = 0.9 * V3.zoom / V3.radius, side = Math.min(cv.width, cv.height);
    gl.uniform3f(gl.getUniformLocation(V3.prog, 's'), k * side / cv.width, k * side / cv.height, 0.5 / V3.radius);
    gl.uniform3fv(gl.getUniformLocation(V3.prog, 'c'), V3.center);
    var ap = gl.getAttribLocation(V3.prog, 'p'), an = gl.getAttribLocation(V3.prog, 'n');
    gl.enableVertexAttribArray(ap); gl.enableVertexAttribArray(an);
    V3.groups.forEach(function (g) {
      // an inlay is flush with the object's face: it wins
      if (g.over) { gl.enable(gl.POLYGON_OFFSET_FILL); gl.polygonOffset(-2, -4); } else gl.disable(gl.POLYGON_OFFSET_FILL);
      gl.bindBuffer(gl.ARRAY_BUFFER, g.buf);
      gl.vertexAttribPointer(ap, 3, gl.FLOAT, false, 24, 0);
      gl.vertexAttribPointer(an, 3, gl.FLOAT, false, 24, 12);
      gl.uniform3fv(gl.getUniformLocation(V3.prog, 'k'), g.rgb);
      gl.drawArrays(gl.TRIANGLES, 0, g.count);
    });
  }

  function wire3d() {
    var cv = $('viewer_canvas'), from = null;
    $('btn_3d').addEventListener('click', ask3d);
    $('apply_all').addEventListener('change', updateTwins);
    $('plate_object').addEventListener('change', updateTwins);
    $('btn_art_save').addEventListener('click', saveArt);
    $('btn_qr').addEventListener('click', function (e) { e.preventDefault(); $('qr_box').hidden = !$('qr_box').hidden; });
    $('btn_qr_make').addEventListener('click', function () {
      var text = $('qr_value').value.trim();
      if (S.busy || !text) return;
      begin('trace', 'status.uploading', { name: 'QR code' });
      send({ action: 'qr', text: text, width_mm: num($('qr_mm').value, 30) });
    });
    $('art_list').addEventListener('change', loadArt);
    $('viewer_close').addEventListener('click', function () { $('viewer').hidden = true; });
    cv.addEventListener('pointerdown', function (e) { from = [e.clientX, e.clientY]; cv.setPointerCapture(e.pointerId); });
    cv.addEventListener('pointerup', function () { from = null; });
    cv.addEventListener('pointermove', function (e) {
      if (!from) return;
      V3.yaw += (e.clientX - from[0]) * 0.01;
      V3.pitch = Math.max(-1.55, Math.min(1.55, V3.pitch + (e.clientY - from[1]) * 0.01));
      from = [e.clientX, e.clientY];
      draw3d();
    });
    cv.addEventListener('wheel', function (e) {
      e.preventDefault(); V3.zoom = Math.max(0.3, Math.min(20, V3.zoom * Math.exp(-e.deltaY * 0.001))); draw3d();
    }, { passive: false });
    window.addEventListener('resize', draw3d);
  }

  function useSvg(path) {
    S.svg = path;
    resetFrame();
    S.askColors = S.settings.ask_colors !== false;   // a new drawing: the assistant
    S.hiddenLayers = [];
    $('mirror').checked = false;
    $('pick_fallback').hidden = true;
    renderSvgLine();
    analyze();
  }

  /* ------------------------------------------------------------ the assistant */
  // Four steps beside the drawing: the file (layers, size, mirror), how many
  // colors, the filaments, the finish (edges, thickness, place on the face).
  // Its controls mirror the sidebar's: a change goes to the sidebar control,
  // which analyzes, remembers and redraws as usual.
  var WIZ_PAGES = 4;
  var WIZ_TITLES = ['wiz.title_drawing', 'wiz.title', 'wiz.title_filaments', 'wiz.title_finish'];
  var WIZ_HINTS = ['wiz.hint_drawing', 'wiz.hint', 'wiz.hint_filaments', 'wiz.hint_finish'];
  var WIZ_MIRRORS = [['wiz_size_mode', 'size_mode'], ['wiz_size_mm', 'size_mm'], ['wiz_mirror', 'mirror'],
                     ['wiz_project_colors', 'project_colors'], ['wiz_thickness_mode', 'thickness_mode'],
                     ['wiz_thickness_mm', 'thickness_mm'], ['wiz_thickness_layers', 'thickness_layers'],
                     ['wiz_face', 'face_select'], ['wiz_first_layer', 'first_layer'], ['wiz_rotation', 'rotation']];
  var SIMPLIFY = { detailed: { precision_mm: 0.01, min_detail_mm: 0.3 },
                   normal: { precision_mm: 0.02, min_detail_mm: 0.4 },
                   simple: { precision_mm: 0.05, min_detail_mm: 0.6 } };

  function openWizard(page) {
    S.wiz.open = true;
    $('wizard').hidden = false;
    $('preview').classList.add('with-wizard');
    showWizardPage(page || 0);
    if (!S.analysis || !S.analysis.levels) analyze({ quiet: true });   // the colors step needs them
  }

  function closeWizard() {
    S.wiz.open = false;
    $('wizard').hidden = true;
    $('preview').classList.remove('with-wizard');
    $('wiz_defs').textContent = '';
    $('wiz_grid').textContent = '';
    S.levelsKey = null;
    renderPreview();
  }

  function showWizardPage(page) {
    S.wiz.page = Math.max(0, Math.min(WIZ_PAGES - 1, page));
    each('#wizard .wiz-page', function (p) { p.hidden = Number(p.getAttribute('data-page')) !== S.wiz.page; });
    each('#wiz_steps li', function (li) {
      var k = Number(li.getAttribute('data-step'));
      li.className = k === S.wiz.page ? 'current' : k < S.wiz.page ? 'done' : '';
    });
    $('wiz_title').textContent = t(WIZ_TITLES[S.wiz.page]);
    $('wiz_hint').textContent = t(WIZ_HINTS[S.wiz.page]);
    $('wiz_back').hidden = S.wiz.page === 0;
    $('wiz_next').textContent = t(S.wiz.page === WIZ_PAGES - 1 ? 'wiz.done' : 'wiz.next');
    // the finish happens on the object; the rest on the drawing
    S.view = S.wiz.page === 3 && S.target === 'plate' && selectedFace() ? 'placement' : 'result';
    syncWizard();
    renderPreview();
  }

  // the assistant's copies of the sidebar controls take their values (and options)
  function syncWizard() {
    if (!S.wiz.open) return;
    WIZ_MIRRORS.forEach(function (pair) {
      var w = $(pair[0]), src = $(pair[1]);
      if (w.tagName === 'SELECT') {
        w.textContent = '';
        Array.prototype.forEach.call(src.options, function (o) {
          var c = el('option', null, o.textContent); c.value = o.value; c.disabled = o.disabled; w.appendChild(c);
        });
        w.disabled = src.disabled;
      }
      if (w.type === 'checkbox') w.checked = src.checked; else w.value = src.value;
    });
    $('wiz_size_mm').parentNode.hidden = $('size_mode').value === 'original';
    $('wiz_size_note').textContent = $('size_note').hidden ? '' : $('size_note').textContent;
    var layers = $('thickness_mode').value === 'layers';
    $('wiz_thickness_mm_box').hidden = layers;
    $('wiz_thickness_layers').hidden = !layers;
    $('wiz_layers_note').textContent = $('layers_note').hidden ? '' : $('layers_note').textContent;
    var plate = S.target === 'plate';
    $('wiz_project_box').hidden = !plate;
    $('wiz_plate_box').hidden = !(plate && selectedFace());
    $('wiz_first_layer_row').hidden = $('first_layer_row').hidden;
    $('wiz_thickness_box').hidden = $('thickness_row').hidden;
    var p = num($('precision_mm').value, 0), d = num($('min_detail_mm').value, 0);
    each('#wiz_simplify button', function (b) {
      var preset = SIMPLIFY[b.getAttribute('data-preset')];
      b.setAttribute('aria-pressed', String(Math.abs(preset.precision_mm - p) < 1e-9 && Math.abs(preset.min_detail_mm - d) < 1e-9));
    });
    renderWizardLayers();
    markAlign();
    if (S.wiz.page === 1) renderWizardColors();
    if (S.wiz.page === 2) renderWizardFilaments();
  }

  // a change in the assistant goes to the sidebar control
  function forwardToSidebar(wid, sid) {
    var w = $(wid);
    var push = function () {
      var src = $(sid);
      if (src.type === 'checkbox') src.checked = w.checked; else src.value = w.value;
      src.dispatchEvent(new Event('input', { bubbles: true }));
      src.dispatchEvent(new Event('change', { bubbles: true }));
      setTimeout(syncWizard, 0);
    };
    w.addEventListener(w.tagName === 'INPUT' && w.type !== 'checkbox' ? 'change' : 'change', push);
  }

  // the file's layers: which ones are printed
  function renderWizardLayers() {
    var box = $('wiz_layers'), list = (S.analysis && S.analysis.layers) || [];
    box.textContent = '';
    if (list.length < 2) {
      box.appendChild(el('p', 'note', t('wiz.one_layer')));
      return;
    }
    list.forEach(function (lay) {
      var row = el('label', 'wiz-check');
      var cb = el('input'); cb.type = 'checkbox'; cb.checked = S.hiddenLayers.indexOf(lay.key) < 0;
      cb.addEventListener('change', function () {
        var at = S.hiddenLayers.indexOf(lay.key);
        if (cb.checked && at >= 0) S.hiddenLayers.splice(at, 1);
        if (!cb.checked && at < 0) S.hiddenLayers.push(lay.key);
        if (S.hiddenLayers.length >= list.length) {           // at least one layer
          S.hiddenLayers.splice(S.hiddenLayers.indexOf(lay.key), 1); cb.checked = true; return;
        }
        renderLayersLine();
        analyze({ quiet: true });
      });
      row.appendChild(cb);
      row.appendChild(el('span', null, (lay.key === 'loose' ? t('wiz.loose') : lay.name || t('wiz.layer_n', { n: Number(lay.key) + 1 }))));
      row.appendChild(el('span', 'wiz-meta', t('col.shapes', { n: lay.shapes })));
      box.appendChild(row);
    });
  }

  function renderLayersLine() {
    var list = (S.analysis && S.analysis.layers) || [];
    $('layers_line').hidden = list.length < 2;
    $('layers_text').textContent = t('wiz.layers_used', { n: list.length - S.hiddenLayers.length, total: list.length }) + ' · ';
  }

  // how many colors: one drawing, recolored for each count through CSS
  // variables (--k0, --k1 ...) and drawn with <use>
  function renderWizardColors() {
    var levels = S.analysis && S.analysis.levels, grid = $('wiz_grid');
    if (!levels) { grid.textContent = ''; grid.appendChild(el('p', 'note', t('status.analyzing', { name: '' }))); return; }
    var current = num($('max_colors').value, 0);
    var key = S.analysis.svg + levels.preview.length + '|' + current + '|' + S.filaments.length;
    if (S.levelsKey === key) return;
    S.levelsKey = key;
    var counts = Object.keys(levels.counts).map(Number).sort(function (a, b) { return a - b; });
    var src = new DOMParser().parseFromString(levels.preview, 'image/svg+xml').documentElement;
    var vb = src.getAttribute('viewBox') || '0 0 1 1';
    var NS = 'http://www.w3.org/2000/svg';
    // a plain group (not a <symbol>): the thumbnails share its coordinates
    var defs = $('wiz_defs'), box = document.createElementNS(NS, 'defs'), sym = document.createElementNS(NS, 'g');
    var keys = [], idx = {};
    defs.textContent = '';
    sym.setAttribute('id', 'svgm_levels');
    Array.prototype.forEach.call(src.querySelectorAll('path[data-key]'), function (p) {
      var k = p.getAttribute('data-key');
      if (!(k in idx)) { idx[k] = keys.length; keys.push(k); }
      var q = document.createElementNS(NS, 'path');
      q.setAttribute('d', p.getAttribute('d'));
      q.setAttribute('fill-rule', 'evenodd');
      q.setAttribute('style', 'fill:var(--k' + idx[k] + ')');
      sym.appendChild(q);
    });
    box.appendChild(sym);
    defs.appendChild(box);
    var suggested = counts.indexOf(S.filaments.length) >= 0 ? S.filaments.length : null;
    grid.textContent = '';
    counts.forEach(function (k) {
      var lv = levels.counts[String(k)];
      var card = el('button', 'wiz-card' + (k === suggested ? ' suggested' : '') + (k === current ? ' current' : ''));
      card.type = 'button';
      card.setAttribute('role', 'listitem');
      card.setAttribute('aria-pressed', String(k === current));
      var svg = document.createElementNS(NS, 'svg'), use = document.createElementNS(NS, 'use');
      svg.setAttribute('class', 'wiz-thumb');
      svg.setAttribute('viewBox', vb);
      svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');
      use.setAttribute('href', '#svgm_levels');
      use.setAttribute('style', keys.map(function (kk, i) { return '--k' + i + ':' + (lv.map[kk] || kk); }).join(';'));
      svg.appendChild(use);
      card.appendChild(svg);
      var sw = el('div', 'wiz-sw');
      lv.colors.forEach(function (c) {
        var chip = el('i'); chip.style.background = c[0]; chip.title = c[0] + ' · ' + fmt(c[1]) + '%';
        sw.appendChild(chip);
      });
      card.appendChild(sw);
      card.appendChild(el('span', 'wiz-n', t('wiz.count', { n: k })));
      if (k === suggested) card.appendChild(el('span', 'wiz-badge', t('wiz.filaments')));
      card.addEventListener('click', function () { chooseColorCount(k); });
      grid.appendChild(card);
    });
  }

  function chooseColorCount(k) {
    $('max_colors').value = k;
    $('max_colors').dispatchEvent(new Event('change', { bubbles: true }));
    S.levelsKey = null;
    renderWizardColors();
  }

  // each color and its filament, as in the sidebar
  function renderWizardFilaments() {
    var box = $('wiz_colors'), a = S.analysis;
    box.textContent = '';
    if (!a) return;
    a.colors.forEach(function (c) {
      var st = S.rows[c.color];
      if (!st) return;
      var row = el('div', 'wiz-fil' + (st.enabled ? '' : ' off'));
      var sw = el('i'); sw.style.background = st.recolor || c.color;
      var name = el('span', null, st.name);
      var sel = el('select'); sel.setAttribute('aria-label', t('col.filament'));
      filamentOptions(sel, st.filament);
      sel.addEventListener('change', function () {
        st.filament = parseInt(sel.value, 10); st.filEdited = true; renderColors(); renderColorsNote();
      });
      row.appendChild(sw); row.appendChild(name); row.appendChild(sel);
      box.appendChild(row);
    });
  }

  // edges: precision and cleanup together
  function applySimplify(name) {
    var preset = SIMPLIFY[name];
    $('precision_mm').value = preset.precision_mm;
    $('min_detail_mm').value = preset.min_detail_mm;
    $('min_detail_mm').dispatchEvent(new Event('change', { bubbles: true }));
    rememberSoon();
    syncWizard();
  }

  // the design against an edge or a corner of the face
  function alignOnFace(ax, ay) {
    var face = selectedFace(), fit = face && placement(S.analysis, face, rotation());
    if (!fit) return;
    var f = screenToFace(ax, ay);
    S.frame.ox = f[0] * fit.roomX;
    S.frame.oy = f[1] * fit.roomY;
    S.view = 'placement';
    renderPreview();
    positionDesign();
    renderAnalysisInfo();
  }

  function wireWizard() {
    WIZ_MIRRORS.forEach(function (pair) { forwardToSidebar(pair[0], pair[1]); });
    $('wiz_close').addEventListener('click', closeWizard);
    $('wiz_back').addEventListener('click', function () { showWizardPage(S.wiz.page - 1); });
    $('wiz_next').addEventListener('click', function () {
      if (S.wiz.page === WIZ_PAGES - 1) closeWizard(); else showWizardPage(S.wiz.page + 1);
    });
    each('#wiz_steps li', function (li) {
      li.addEventListener('click', function () { showWizardPage(Number(li.getAttribute('data-step'))); });
    });
    $('wiz_match').addEventListener('click', function () { $('btn_auto_fil').click(); renderWizardFilaments(); });
    each('#wiz_simplify button', function (b) {
      b.addEventListener('click', function () { applySimplify(b.getAttribute('data-preset')); });
    });
    each('#wiz_align button', function (b) {
      b.addEventListener('click', function () {
        alignOnFace(Number(b.getAttribute('data-ax')), Number(b.getAttribute('data-ay')));
      });
    });
    $('btn_wizard').addEventListener('click', function () {
      if (!S.svg) { setStatus('error.no_svg', null, 'err'); return; }
      openWizard(0);
    });
    $('btn_wizard_colors').addEventListener('click', function () {
      if (!S.svg) { setStatus('error.no_svg', null, 'err'); return; }
      openWizard(1);
    });
    $('btn_layers').addEventListener('click', function (e) { e.preventDefault(); openWizard(0); });
  }

  /* ------------------------------------------------------------ messages */
  function receive(data) {
    var m = data;
    if (typeof m === 'string') { try { m = JSON.parse(m); } catch (e) { return; } }
    if (!m || typeof m !== 'object') return;
    switch (m.type) {
      case 'init': onInit(m); break;
      case 'i18n': S.cat = m.catalog || S.cat; S.lang = m.lang || S.lang; applyI18n(); break;
      case 'filaments': onFilaments(m); break;
      case 'picked': onPicked(m); break;
      case 'preview3d': on3d(m); break;
      case 'arts': onArts(m); break;
      case 'backups': onBackups(m); break;
      case 'analysis': onAnalysis(m); break;
      case 'plate': onPlate(m); break;
      case 'faces': onFaces(m); break;
      case 'face_context': onFaceContext(m); break;
      case 'paint_fill': onPaintFill(m); break;
      case 'colors_info': onColorsInfo(m); break;
      case 'progress':
        if (S.busy) { setBar(m.pct); if (!S.quiet && m.text) setStatus(null, null, 'busy', m.text); }
        break;
      case 'log': if (m.level !== 'info') console.warn('[svg multicolor]', m.text); break;
      case 'done': onDone(m); break;
      case 'cancelled': end(); setStatus(null, null, '', m.text); break;
      case 'saved': if (!m.ok) setStatus(null, null, 'err', m.text); break;
      case 'error':
        if (m.action === 'face_context') break;      // the drawing around the face is a bonus
        if (m.action === 'paint_fill') { setStatus(null, null, 'err', m.text); break; }
        S.plateApply = false;
        S.plateThen = null;
        S.queueSent = false;
        S.facesApply = false;
        if (S.busy) end();
        if (m.action === 'pick' || m.action === 'upload') { showPickFallback(m.text); }
        setStatus(null, null, 'err', m.text);
        break;
      default: break;
    }
  }

  function onInit(m) {
    S.presetLayers = m.layers || null;
    S.cat = m.catalog || S.cat;
    S.lang = m.lang || S.lang;
    S.mode = m.mode || S.mode;
    S.settings = m.settings || {};
    fillForm(S.settings);
    onFilaments({ filaments: m.filaments, silent: true, init: true });
    applyI18n();
    setStatus('status.ready');
    send({ action: 'arts' });
    if (S.target === 'plate') readPlate(false);
  }

  function onFilaments(m) {
    var list = (m.filaments || []).map(function (f) {
      return { n: parseInt(f.n, 10), name: f.name || '', color: f.color || '' };
    });
    var sig = JSON.stringify(list);
    var changed = sig !== S.filSig;
    S.filSig = sig;
    S.filaments = list;
    if (!changed) return;
    renderBaseFilament();
    if (!m.init && S.analysis) analyze({ quiet: true });   // new suggestions for the new filaments
    else renderColors();
  }

  function showPickFallback(text) {
    $('pick_error').textContent = text || '';
    $('pick_fallback').hidden = false;
  }

  function onPicked(m) {
    if (S.busy === 'pick' || S.busy === 'upload' || S.busy === 'trace') end();
    if (m.failed) { showPickFallback(m.text); setStatus(null, null, 'err', m.text); return; }
    if (!m.path) { setStatus('status.pick_cancelled'); return; }
    // a drawn picture comes at the size asked for
    if (m.traced) { $('size_mode').value = 'original'; updateSizeMode(); }
    if (m.kind === 'svg') useSvg(m.path);
  }

  function onAnalysis(m) {
    var quiet = S.quiet;
    var ask = S.askColors;
    S.askColors = false;
    var sameFile = S.analysis && S.analysis.svg_input === S.svg;
    m.svg_input = S.svg;
    if (!sameFile) S.rows = {};
    mergeRows(m.colors);
    S.analysis = m;
    applyArt();
    end();
    renderPreview();
    renderAnalysisInfo();
    renderColors();
    if (!quiet) {
      setStatus(m.raw_count !== m.colors.length ? 'status.analyzed_reduced' : 'status.analyzed',
                { n: m.colors.length, raw: m.raw_count }, 'ok');
    } else if (S.status.cls !== 'err') {
      setStatus('status.updated', null, 'ok');
    }
    renderLayersLine();
    if (ask) openWizard(0);
    else if (S.wiz.open) syncWizard();
  }

  // OrcaSlicer also calls a project unsaved when presets were edited and not
  // saved as presets, and Ctrl+S does not change that. When the plate is
  // still what the saved file has, reopening the file loses nothing of it.
  function onlyPresetsUnsaved(m) {
    return m.presets_dirty === true && m.plate_saved === true;
  }

  function plateProblem(m) {
    var item = plateItem();
    if (!(m.objects || []).length) return ['status.plate_empty'];
    if (!m.project) return ['status.plate_unsaved'];
    if (m.project_error) return [null, null, m.project_error];
    if (m.dirty && !onlyPresetsUnsaved(m)) return ['apply.dirty'];
    if (!item) return ['error.no_object'];
    if (!item.object_id) return ['plate.no_match', { name: item.name }];
    return null;
  }

  function onPlate(m) {
    var apply = S.plateApply, then = S.plateThen;
    S.plateApply = false;
    S.plateThen = null;
    // read now and then: redraw only what changed (an open list must stay open)
    var sig = JSON.stringify([m.project, m.project_mtime, m.dirty, m.presets_dirty, m.plate_saved, m.project_error,
      (m.objects || []).map(function (o) { return [o.name, o.size, o.object_id]; })]);
    var changed = sig !== S.plateSig;
    S.plateSig = sig;
    S.plate = m;
    if (changed || apply) { renderPlate(); renderFaces(); }
    if (changed && m.project) send({ action: 'backups', project: m.project });
    var problem = apply ? plateProblem(m) : null;
    if (apply && !problem && then) { then(); return; }
    if (apply && !problem) {
      // the surface list must be the one of the file that will be changed
      if (facesFresh()) sendApply(); else requestFaces(true);
      return;
    }
    if (S.busy === 'plate') end();
    if (changed || apply) renderPreview();
    if (problem) { setStatus(problem[0], problem[1], 'err', problem[2]); return; }
    ensureFaces();
  }

  function onDone(m) {
    end();
    S.lastDone = m;
    if (S.queueSent) { S.queueSent = false; S.queue = []; renderQueue(); }
    S.notes = m.notes || [];
    renderAnalysisInfo();
    $('btn_open_folder').hidden = false;
    if (m.open_after) {
      setStatus('status.reopening', null, 'ok');
      send({ action: 'open_path', path: m.path });
    } else {
      setStatus(null, null, 'ok', m.text);
    }
  }

  // changing where the design goes shows it there
  function showPlacement() {
    if (S.target === 'plate' && selectedFace()) S.view = 'placement';
    renderPreview();
  }

  /* ------------------------------------------------------------ wiring */
  function wire() {
    $('btn_svg_pick').addEventListener('click', pick);
    $('btn_svg_upload').addEventListener('click', function (e) { e.preventDefault(); $('svg_file').click(); });
    $('svg_file').addEventListener('change', function () { upload($('svg_file')); });
    $('btn_image').addEventListener('click', function (e) { e.preventDefault(); $('image_file').click(); });
    $('image_file').addEventListener('change', function () { uploadImage($('image_file')); });
    $('btn_text').addEventListener('click', function (e) {
      e.preventDefault(); $('text_box').hidden = !$('text_box').hidden;
      if (!$('text_box').hidden) $('text_value').focus();
    });
    $('btn_text_make').addEventListener('click', makeText);
    wire3d();
    wireDrop();

    $('size_mode').addEventListener('change', updateSizeMode);
    $('merge_tolerance').addEventListener('input', updateMergeOut);
    $('base_thickness_mm').addEventListener('input', updateTarget);
    each('[data-opt]', function (e) {
      var k = e.getAttribute('data-opt');
      e.addEventListener('change', rememberSoon);
      if (REANALYZE.indexOf(k) >= 0) e.addEventListener('change', scheduleAnalyze);
      if (PLACEMENT.indexOf(k) >= 0) {
        e.addEventListener(e.tagName === 'INPUT' ? 'input' : 'change', showPlacement);
      }
    });
    each('input[name=target]', function (r) {
      r.addEventListener('change', function () {
        if (!r.checked) return;
        S.target = r.value;
        updateTarget();
        updateLayers();
        renderPreview();
        rememberSoon();
        if (S.target === 'plate' && !S.busy) readPlate(false);
      });
    });

    $('plate_object').addEventListener('change', function () {
      renderFaces();
      renderPreview();
      ensureFaces();
    });
    $('face_select').addEventListener('change', function () {
      if (!facesMatchItem()) return;
      S.faces.chosen = parseInt($('face_select').value, 10);
      resetFrame();
      var f = selectedFace();
      if (f) {
        S.faceWant = { project: S.faces.project, object_id: S.faces.object_id,
                       dir: f.dir, w: f.w, h: f.h, z: f.z };
      }
      renderFaces();
      showPlacement();
    });

    $('view_seg').addEventListener('click', function (e) {
      var b = e.target.closest('button[data-view]'); if (!b) return;
      S.view = b.getAttribute('data-view');
      renderPreview();
    });

    $('btn_auto_fil').addEventListener('click', function () {
      if (!S.analysis) return;
      S.analysis.colors.forEach(function (c) {
        var st = S.rows[c.color]; st.filament = st.suggested; st.filEdited = false;
      });
      renderColors();
      setStatus('status.matched', null, 'ok');
    });

    $('btn_plate_read').addEventListener('click', function () { readPlate(false); });
    $('btn_remove').addEventListener('click', removeDesign);
    $('btn_queue_add').addEventListener('click', queueAdd);
    $('btn_queue_run').addEventListener('click', queueRun);
    $('btn_queue_clear').addEventListener('click', function () { S.queue = []; renderQueue(); });
    $('btn_restore').addEventListener('click', restoreBackup);
    wireWizard();

    // the design on the face: drag to move, its corner to resize
    $('wiz_turn').addEventListener('click', function () { $('btn_turn_view').click(); });
    $('btn_turn_view').addEventListener('click', function () {
      S.viewTurn = (viewTurn() + 90) % 360;
      renderPlacement();
      renderFramePos();
    });
    $('preview_place').addEventListener('pointerdown', startDrag);
    S.rulers = readFlag('svgm_rulers', false);
    S.guidesOn = readFlag('svgm_guides', true);
    $('btn_rulers').addEventListener('click', function () { S.rulers = !S.rulers; saveFlag('svgm_rulers', S.rulers); renderGuides(); renderPaintBar(); });
    $('btn_guides').addEventListener('click', function () { S.guidesOn = !S.guidesOn; saveFlag('svgm_guides', S.guidesOn); renderGuides(); renderPaintBar(); });
    $('btn_guides_clear').addEventListener('click', function () { var g = guideStore(); g.v.length = g.h.length = 0; renderGuides(); renderPaintBar(); });
    [['ruler_t', 'h'], ['ruler_b', 'h'], ['ruler_l', 'v'], ['ruler_r', 'v']].forEach(function (p) {
      $(p[0]).addEventListener('pointerdown', function (e) { if (e.button === 0) newGuide(p[1], e); });
    });
    $('preview_place').addEventListener('pointerdown', function (e) {
      var hit = e.button === 0 && S.tool === 'move' && e.target.closest && e.target.closest('.guide-hit');
      if (hit) { e.preventDefault(); trackGuide(hit.getAttribute('data-axis'), Number(hit.getAttribute('data-i'))); }
    });
    $('preview_place').addEventListener('dblclick', function (e) {
      var hit = e.target.closest && e.target.closest('.guide-hit');
      if (hit) { guideStore()[hit.getAttribute('data-axis')].splice(Number(hit.getAttribute('data-i')), 1); renderGuides(); renderPaintBar(); }
    });
    if (window.ResizeObserver) new ResizeObserver(renderGuides).observe($('preview_place'));
    $('preview_place').addEventListener('pointermove', moveDrag);
    $('preview_place').addEventListener('pointerup', endDrag);
    $('preview_place').addEventListener('pointercancel', endDrag);
    $('btn_center').addEventListener('click', function () {
      resetFrame(); positionDesign(); renderAnalysisInfo();
    });
    $('btn_fill').addEventListener('click', fillFace);
    each('#paint_tools button', function (b) {
      b.addEventListener('click', function () { setTool(b.getAttribute('data-tool')); });
    });
    $('paint_size').addEventListener('change', renderPaintBar);
    $('paint_color').addEventListener('click', togglePaintPop);
    document.addEventListener('pointerdown', function (e) {
      if (!$('paint_pop').hidden && !e.target.closest('#paint_color_box')) closePaintPop();
    });
    ['keydown', 'keyup'].forEach(function (type) {
      window.addEventListener(type, function (e) {
        if (e.key === 'Control' || e.key === 'Alt' || e.key === 'Meta') setPicking(e.ctrlKey || e.altKey || e.metaKey);
        // Alt is the zoom key here: it must not open OrcaSlicer's menu when let go
        if (e.key === 'Alt' && currentView() === 'placement') e.preventDefault();
      });
    });
    window.addEventListener('blur', function () { setPicking(false); S.spaceDown = false; });
    $('preview_place').addEventListener('wheel', onWheel, { passive: false });
    $('preview_place').addEventListener('auxclick', function (e) { if (e.button === 1) e.preventDefault(); });
    $('paint_zoom_fit').addEventListener('click', fitView);
    // Space held over the view: a drag moves it (not while typing)
    ['keydown', 'keyup'].forEach(function (type) {
      window.addEventListener(type, function (e) {
        if (e.code !== 'Space' || currentView() !== 'placement') return;
        var tag = (e.target && e.target.tagName) || '';
        if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || tag === 'BUTTON') return;
        e.preventDefault();
        S.spaceDown = type === 'keydown';
        $('preview_place').classList.toggle('pan-ready', S.spaceDown);
      });
    });
    $('preview_place').addEventListener('pointerleave', function () {
      var ring = $('preview_place').querySelector('.brush-ring');
      if (ring && !stroke) ring.setAttribute('visibility', 'hidden');
    });
    $('paint_undo').addEventListener('click', function () { paintOps().pop(); renderPaint(); });
    $('paint_clear').addEventListener('click', function () { S.paint.ops = []; renderPaint(); });
    $('wiz_fill').addEventListener('click', function () { S.view = 'placement'; renderPreview(); fillFace(); });
    $('repeat_around').addEventListener('input', function () { if (currentView() === 'placement') renderPlacement(); });
    ['thickness_mode', 'thickness_layers', 'layer_height_mm', 'first_layer', 'base_thickness_mm'].forEach(function (id) {
      $(id).addEventListener('input', updateLayers);
      $(id).addEventListener('change', updateLayers);
    });

    // a color of the drawing: its filament (Ctrl/Shift + click: several)
    $('preview').addEventListener('click', function (e) {
      if (e.target.closest('#fil_pop') || e.target.closest('#wizard') || e.target.closest('#paint_bar')) return;
      if (S.tool !== 'move' && e.target.closest('#preview_place')) return;      // painting, not picking
      if (S.dragEnd && Date.now() - S.dragEnd < 300) return;      // the end of a drag, not a click
      var p = e.target.closest('path[data-key]');
      var key = p && p.getAttribute('data-key');
      if (!key || !S.rows[key]) { closePicker(); return; }
      openPicker(key, e.ctrlKey || e.metaKey || e.shiftKey, e.clientX, e.clientY);
    });
    document.addEventListener('mousedown', function (e) {
      if (!$('fil_pop').hidden && !e.target.closest('#preview')) closePicker();
    });
    $('fp_color').addEventListener('change', function () {
      var value = $('fp_color').value;
      finishPick(picked.map(function (key) { return setRecolor(key, value); }));
    });
    $('fp_off').addEventListener('click', function () {
      var on = picked.every(function (key) { return !S.rows[key].enabled; });
      picked.forEach(function (key) { S.rows[key].enabled = on; });
      finishPick([]);
    });
    $('btn_run').addEventListener('click', run);
    $('btn_open_folder').addEventListener('click', function (e) {
      e.preventDefault();
      if (S.lastDone) send({ action: 'open_path', path: S.lastDone.folder });
    });

    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !$('wizard').hidden) { e.preventDefault(); closeWizard(); return; }
      if (e.key === 'Escape' && !$('paint_pop').hidden) { e.preventDefault(); closePaintPop(); return; }
      if (e.key === 'Escape' && !$('fil_pop').hidden) { e.preventDefault(); closePicker(); return; }
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); run(); }
      nudgeDesign(e);
    });

    // coming back to this tab: the plate may have changed in the Prepare tab
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden && S.target === 'plate' && !S.busy && Date.now() - S.plateReadAt > 2000) {
        readPlate(false);
      }
    });
    // nor changes to the plate in Prepare (a project opened, an object added)
    setInterval(function () {
      if (S.target !== 'plate' || S.busy || document.hidden || Date.now() - S.plateReadAt < 3000) return;
      S.plateReadAt = Date.now();
      send({ action: 'plate' });
    }, 3000);
    // OrcaSlicer does not announce filament changes; check now and then
    setInterval(function () {
      if (!S.busy && !document.hidden) send({ action: 'filaments', silent: true });
    }, 20000);
  }

  wire();
  applyI18n();
  start();
  if (S.mode === 'dev') window.__svgmUse = useSvg;   // dev server preloading
})();
