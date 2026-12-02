/* WebUIplus 黑匣子查看器：调用框架 /api/debug/blackbox */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  function status(text) { $('bb-status').textContent = text || ''; }

  function api(path, options) {
    return fetch(path, Object.assign({ credentials: 'same-origin' }, options || {}))
      .then(function (r) { return r.json().then(function (j) { return { r: r, j: j }; }); });
  }

  function renderStats(stats) {
    if (!stats) { $('bb-stats').textContent = ''; return; }
    $('bb-stats').textContent = [
      '启用: ' + stats.enabled,
      '容量: ' + stats.used_bytes + ' / ' + stats.max_bytes + ' 字节',
      '帧数: ' + stats.frames + '  事件数: ' + stats.events,
      '丢弃帧: ' + stats.dropped + '  序号: ' + stats.seq
    ].join('\n');
  }

  function frameText(f, idx) {
    var step = f.step === null || f.step === undefined ? '-' : '#' + f.step;
    var s = '[' + (idx || '') + '] [' + (f.ts || '') + '] ' + step + ' ' + (f.stage || '');
    if (f.plugin) { s += ' <' + f.plugin + '>'; }
    if (f.fn) { s += ' fn=' + f.fn; }
    if (f.eid) { s += ' (' + f.eid + ')'; }
    if (f.to) { s += ' ->' + f.to; }
    if (f.msg) { s += ' :: ' + f.msg; }
    return s;
  }

  function renderLines(lines) {
    var box = $('bb-output');
    box.textContent = '';
    lines.forEach(function (line) {
      var div = document.createElement('div');
      div.className = 'bb-line';
      div.textContent = line;
      box.appendChild(div);
    });
  }

  function refreshFrames() {
    status('刷新中…');
    return api('/api/debug/blackbox?limit=200').then(function (out) {
      if (out.j.code !== 0) { status(out.j.data || out.j.msg || '加载失败'); return; }
      renderStats(out.j.data.stats);
      var frames = out.j.data.frames || [];
      renderLines(frames.map(function (f, i) { return frameText(f, i + 1); }));
      status('共 ' + frames.length + ' 帧');
    }).catch(function (e) { status(String(e)); });
  }

  function refreshRecent() {
    status('加载最近事件…');
    return api('/api/debug/blackbox?recent=1').then(function (out) {
      if (out.j.code !== 0) { status(out.j.data || out.j.msg || '加载失败'); return; }
      renderStats(out.j.data.stats);
      var items = out.j.data.recent_events || [];
      var lines = items.map(function (e) {
        var stuck = e.stuck_at
          ? '卡在 #' + e.stuck_at.step + ' ' + e.stuck_at.stage
          : '已完成';
        return e.event_id + ': ' + stuck + '（链路 ' + e.steps + ' 帧）';
      });
      if (!lines.length) { lines = ['（无事件记录）']; }
      renderLines(lines);
      status('最近 ' + lines.length + ' 个事件');
    }).catch(function (e) { status(String(e)); });
  }

  function viewTrace() {
    var eid = $('bb-event').value.trim();
    if (!eid) { status('请输入事件 ID'); return; }
    status('加载链路…');
    api('/api/debug/blackbox?event_id=' + encodeURIComponent(eid)).then(function (out) {
      if (out.j.code !== 0) { status(out.j.data || out.j.msg || '加载失败'); return; }
      var data = out.j.data;
      var lines = (data.trace || []).map(function (f, i) { return frameText(f, i + 1); });
      lines.push('---');
      lines.push(data.stuck_at
        ? '状态: 卡在第 ' + data.stuck_at.step + ' 步 [' + data.stuck_at.stage + ']'
        : '状态: 已完成（已抵达 DONE）');
      renderLines(lines);
      status('事件 ' + eid + ' 共 ' + (data.trace || []).length + ' 帧');
    }).catch(function (e) { status(String(e)); });
  }

  function clearBlackbox() {
    if (!window.confirm('确认清空内存黑匣子？此操作不可恢复。')) { return; }
    status('清空中…');
    api('/api/debug/blackbox/clear', { method: 'POST' }).then(function (out) {
      status(out.j.code === 0 ? '已清空' : (out.j.data || out.j.msg || '清空失败'));
      if (out.j.code === 0) { refreshFrames(); }
    }).catch(function (e) { status(String(e)); });
  }

  document.addEventListener('DOMContentLoaded', function () {
    refreshFrames();
    $('bb-refresh').onclick = refreshFrames;
    $('bb-recent').onclick = refreshRecent;
    $('bb-trace').onclick = viewTrace;
    $('bb-clear').onclick = clearBlackbox;
    $('bb-event').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { viewTrace(); }
    });
    $('bb-auto').addEventListener('change', function () {
      if ($('bb-auto').checked) {
        window.bbTimer = window.setInterval(refreshFrames, 5000);
      } else if (window.bbTimer) {
        window.clearInterval(window.bbTimer);
        window.bbTimer = null;
      }
    });
  });
})();
