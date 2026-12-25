/* Social Scheduler calendar helpers — pure date logic shared by app.js and tests (no DOM). */
(function (root) {
  'use strict';

  function pad2(n) { return n < 10 ? '0' + n : String(n); }

  function parseYmd(ymd) {
    var parts = String(ymd || '').slice(0, 10).split('-').map(Number);
    if (parts.length !== 3 || !parts[0] || !parts[1] || !parts[2]) {
      var now = new Date();
      return new Date(now.getFullYear(), now.getMonth(), now.getDate());
    }
    return new Date(parts[0], parts[1] - 1, parts[2]);
  }

  function formatYmd(d) {
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
  }

  function monthStartOf(ymd) {
    var d = parseYmd(ymd);
    return formatYmd(new Date(d.getFullYear(), d.getMonth(), 1));
  }

  function addMonths(monthFirst, delta) {
    var d = parseYmd(monthFirst);
    return formatYmd(new Date(d.getFullYear(), d.getMonth() + delta, 1));
  }

  /* Month to show when the month toggle is pressed: stay on the current month if already in month view
     (re-pressing must not jump back), otherwise the month holding most of the current Monday-first week. */
  function monthOnEnter(calMode, weekStart, monthStart) {
    if (calMode === 'month' && monthStart) return monthStartOf(monthStart);
    var d = parseYmd(weekStart);
    return monthStartOf(formatYmd(new Date(d.getFullYear(), d.getMonth(), d.getDate() + 3)));
  }

  function monthLabel(monthFirst) {
    var d = parseYmd(monthFirst);
    return d.getFullYear() + ' 年 ' + (d.getMonth() + 1) + ' 月';
  }

  /* Monday-first weeks covering the whole month: [[{ymd, inMonth}, x7], ...] (4–6 weeks). */
  function buildMonthGrid(monthFirst) {
    var first = parseYmd(monthStartOf(monthFirst));
    var month = first.getMonth();
    var cursor = new Date(first.getFullYear(), month, 1);
    var dow = cursor.getDay();
    cursor.setDate(cursor.getDate() - (dow === 0 ? 6 : dow - 1));

    var weeks = [];
    do {
      var week = [];
      for (var i = 0; i < 7; i++) {
        week.push({ ymd: formatYmd(cursor), inMonth: cursor.getMonth() === month });
        cursor.setDate(cursor.getDate() + 1);
      }
      weeks.push(week);
    } while (cursor.getMonth() === month);
    return weeks;
  }

  /* { 'YYYY-MM-DD': [post, ...] } sorted by scheduled time; unscheduled posts are skipped. */
  function groupPostsByDay(posts) {
    var out = {};
    (posts || []).forEach(function (p) {
      var at = String((p && p.scheduled_at) || '');
      if (at.length < 10) return;
      var key = at.slice(0, 10);
      (out[key] = out[key] || []).push(p);
    });
    Object.keys(out).forEach(function (k) {
      out[k].sort(function (a, b) {
        return String(a.scheduled_at).localeCompare(String(b.scheduled_at));
      });
    });
    return out;
  }

  var api = {
    monthStartOf: monthStartOf,
    addMonths: addMonths,
    monthOnEnter: monthOnEnter,
    monthLabel: monthLabel,
    buildMonthGrid: buildMonthGrid,
    groupPostsByDay: groupPostsByDay
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  } else {
    root.SocialCalendar = api;
  }
})(typeof self !== 'undefined' ? self : this);
