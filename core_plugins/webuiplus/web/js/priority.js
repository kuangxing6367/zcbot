/* WebUIplus 插件优先级画布：拖动节点调整顺序，复用 /api/plugins/<name>/priority */
(function () {
  'use strict';

  var list = [];
  var drag = null;
  var STEP = 104;
  var TOP = 24;
  var NODE_H = 72;
  var $ = function (id) { return document.getElementById(id); };

  function status(text, isError) {
    var el = $('status');
    el.textContent = text || '';
    el.style.color = isError ? '#c0392b' : '';
  }

  function api(path, options) {
    return fetch(path, Object.assign({ credentials: 'same-origin' }, options || {}))
      .then(function (r) { return r.json().then(function (j) { return { r: r, j: j }; }); });
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text != null) { node.textContent = String(text); }
    return node;
  }

  function render() {
    var canvas = $('canvas');
    canvas.textContent = '';
    canvas.style.height = Math.max(160, TOP * 2 + list.length * STEP) + 'px';

    list.forEach(function (p, i) {
      var card = el('div', 'prio-node');
      card.dataset.index = String(i);
      card.style.top = (TOP + i * STEP) + 'px';
      card.style.height = NODE_H + 'px';

      card.appendChild(el('span', 'prio-handle', '⋮⋮'));
      var main = el('div', 'prio-main');
      main.appendChild(el('div', 'prio-title', p.plugin_name));
      var meta = el('div', 'prio-meta');
      meta.appendChild(document.createTextNode(
        '优先级 ' + p.priority + ' · 声明 ' + p.priority_declared + ' · ' +
        (p.priority_source === 'override' ? '手动覆盖' : '插件声明') + ' · ' +
        (p.is_loaded ? '已加载' : (p.status || '未加载'))));
      main.appendChild(meta);
      card.appendChild(main);

      var reset = el('button', 'prio-reset', '重置');
      reset.type = 'button';
      reset.disabled = p.priority_source !== 'override';
      reset.onclick = function (e) {
        e.stopPropagation();
        resetPriority(p.plugin_name);
      };
      card.appendChild(reset);

      card.addEventListener('pointerdown', function (e) { startDrag(e, i); });
      canvas.appendChild(card);
    });
  }

  function load() {
    status('加载中…');
    return api('/api/plugins').then(function (out) {
      if (out.j.code !== 0) { status(out.j.msg || '加载失败', true); return; }
      list = (out.j.data || []).slice().sort(function (a, b) {
        return (a.priority - b.priority) ||
          String(a.plugin_name).localeCompare(String(b.plugin_name));
      });
      render();
      status('共 ' + list.length + ' 个插件，拖动节点调整顺序');
    }).catch(function (e) { status(String(e), true); });
  }

  function putPriority(name, payload) {
    return api('/api/plugins/' + encodeURIComponent(name) + '/priority', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    }).then(function (out) {
      if (out.j.code !== 0) { throw new Error(out.j.msg || '保存失败'); }
      return out.j.data;
    });
  }

  function startDrag(e, index) {
    if (e.button !== 0 || e.target.closest('button')) { return; }
    e.preventDefault();
    var card = e.currentTarget;
    drag = {
      card: card, index: index, startY: e.clientY, target: index, moved: false
    };
    card.classList.add('dragging');
    card.style.zIndex = '20';
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp, { once: true });
    window.addEventListener('pointercancel', onUp, { once: true });
  }

  function onMove(e) {
    if (!drag) { return; }
    var dy = e.clientY - drag.startY;
    drag.moved = drag.moved || Math.abs(dy) > 4;
    drag.card.style.transform = 'translateY(' + dy + 'px)';
    var target = Math.round(dy / STEP) + drag.index;
    target = Math.max(0, Math.min(list.length - 1, target));
    if (target !== drag.target) {
      drag.target = target;
      var canvas = $('canvas');
      Array.prototype.forEach.call(canvas.children, function (node) {
        node.classList.toggle(
          'drop-target', Number(node.dataset.index) === target && target !== drag.index);
      });
    }
  }

  function onUp() {
    if (!drag) { return; }
    window.removeEventListener('pointermove', onMove);
    drag.card.style.transform = '';
    drag.card.style.zIndex = '';
    drag.card.classList.remove('dragging');
    Array.prototype.forEach.call($('canvas').children, function (node) {
      node.classList.remove('drop-target');
    });
    var from = drag.index;
    var to = drag.target;
    var moved = drag.moved;
    drag = null;
    if (moved && from !== to) {
      moveTo(from, to);
    } else {
      render();
    }
  }

  function renumberAndSave(ordered) {
    status('重排中…');
    var chain = Promise.resolve();
    ordered.forEach(function (p, i) {
      var nextPriority = (i + 1) * 10;
      if (p.priority !== nextPriority) {
        chain = chain.then(function () {
          return putPriority(p.plugin_name, { priority: nextPriority });
        });
      }
    });
    return chain.then(load).catch(function (e) {
      status(String(e.message || e), true);
    });
  }

  function moveTo(from, to) {
    if (from < 0 || to < 0 || from >= list.length || to >= list.length || from === to) {
      return;
    }
    var moved = list[from];
    var rest = list.slice();
    rest.splice(from, 1);
    rest.splice(to, 0, moved);
    var prev = rest[to - 1];
    var next = rest[to + 1];
    var target;
    if (!prev && !next) { return; }
    if (!prev) {
      target = next.priority - 10;
    } else if (!next) {
      target = prev.priority + 10;
    } else if (next.priority - prev.priority > 1) {
      target = Math.floor((prev.priority + next.priority) / 2);
    } else {
      return renumberAndSave(rest);
    }
    status('保存中…');
    putPriority(moved.plugin_name, { priority: target }).then(load)
      .catch(function (e) { status(String(e.message || e), true); });
  }

  function resetPriority(name) {
    status('重置中…');
    putPriority(name, { reset: true }).then(load)
      .catch(function (e) { status(String(e.message || e), true); });
  }

  document.addEventListener('DOMContentLoaded', function () {
    load();
    $('reload').onclick = load;
  });
})();
